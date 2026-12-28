# routes/consultancy_calendar.py - Phase 3B: Shared Client Visit & Training Calendar
# Automatically aggregates:
#   1. Scheduled Training Days & Stages from Phase 3 Project Checklists (Checklist_Stages.Target_Date)
#   2. Target Store Launch Dates from Phase 3 Project Checklists (Checklist_Projects.Target_Launch_Date)
#   3. Recurring Monthly Food Safety Retainer Visits from Phase 2A Signed/Active Retainer Agreements
#   4. Optional KE Shared Pending Receivables / PDC Deposit Reminders (strictly KE_SHARED, never private solo ledgers)
#   5. Custom Client Site Visits, Discovery Calls, R&D Tastings & Partner Schedule Blocks (Calendar_Events CRUD)
# Supports Monthly Grid View, Chronological Agenda View, Printable A4 Schedule & .ics Calendar Export.
from flask import request, redirect, session, render_template, send_file
from datetime import datetime, date, timedelta
from urllib.parse import quote
import calendar as pycal
import sqlite3
import io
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

CUSTOM_EVENT_TYPES = {
    'SITE_VISIT': 'Client Site Visit',
    'CLIENT_CALL': 'Client Call / Discovery',
    'RETAINER_AUDIT': 'Food Safety Retainer Visit',
    'TASTING_RD': 'Menu R&D / Tasting Session',
    'TRAINING_EXTRA': 'Extra Training / Supervision',
    'ADMIN_DEADLINE': 'Deliverable / Admin Deadline',
    'INTERNAL_BLOCK': 'Internal / Partner Block',
}

ALL_SOURCE_LABELS = {
    'CHECKLIST_STAGE': 'Training Day (Checklist)',
    'CHECKLIST_LAUNCH': 'Target Store Launch',
    'RETAINER_RECURRING': 'Retainer Audit (Auto)',
    'CUSTOM_EVENT': 'Custom Visit / Call',
    'KE_PDC_DUE': 'KE Shared PDC / AR Due',
}

EVENT_STATUSES = ['Scheduled', 'Confirmed', 'Completed', 'Rescheduled', 'Cancelled']

DEFAULT_PARTNER_OPTIONS = ['Both Partners', 'Jake', 'Myrvyne']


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


def _parse_iso_date(val):
    s = _clean_text(val, '')
    if not s:
        return None
    try:
        return datetime.strptime(s[:10], '%Y-%m-%d').date()
    except Exception:
        return None


def _parse_month_param(raw_month):
    s = _clean_text(raw_month, '')
    if re.match(r'^\d{4}-\d{2}$', s):
        try:
            y, m = int(s[:4]), int(s[5:7])
            if 1990 <= y <= 2100 and 1 <= m <= 12:
                return y, m
        except Exception:
            pass
    today = date.today()
    return today.year, today.month


def _add_months_clamped(base_dt, months_ahead):
    """Adds months_ahead to base_dt, clamping the day to the last day of the target month."""
    total_m = (base_dt.year * 12 + (base_dt.month - 1)) + months_ahead
    y = total_m // 12
    m = (total_m % 12) + 1
    last_d = pycal.monthrange(y, m)[1]
    return date(y, m, min(base_dt.day, last_d))


def _shift_month(year, month, delta):
    total_m = (year * 12 + (month - 1)) + delta
    return total_m // 12, (total_m % 12) + 1


def _fmt_time_12h(hhmm):
    s = _clean_text(hhmm, '')
    if not s or ':' not in s:
        return ''
    try:
        dt = datetime.strptime(s[:5], '%H:%M')
        return dt.strftime('%I:%M %p').lstrip('0')
    except Exception:
        return s


def ensure_calendar_tables(conn):
    """Creates Phase 3B Shared Calendar tables inside consultancy_hq.db."""
    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS Calendar_Events (
            Event_ID TEXT PRIMARY KEY,
            Title TEXT NOT NULL,
            Event_Type TEXT NOT NULL DEFAULT 'SITE_VISIT',
            Event_Date TEXT NOT NULL,
            Start_Time TEXT DEFAULT '',
            End_Time TEXT DEFAULT '',
            Client_Name TEXT DEFAULT '',
            Location TEXT DEFAULT '',
            Assigned_Partner TEXT DEFAULT 'Both Partners',
            Status TEXT DEFAULT 'Scheduled',
            Linked_Project_ID TEXT DEFAULT '',
            Linked_Proposal_ID TEXT DEFAULT '',
            Source_Key TEXT DEFAULT '',
            Notes TEXT DEFAULT '',
            Created_By TEXT DEFAULT '',
            Updated_By TEXT DEFAULT '',
            Created_At TEXT DEFAULT '',
            Updated_At TEXT DEFAULT ''
        )
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS idx_cal_events_date ON Calendar_Events(Event_Date)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_cal_events_source ON Calendar_Events(Source_Key)")


def _collect_calendar_events(cur, range_start, range_end, include_pdc=False):
    """
    Aggregates all calendar events between range_start and range_end (inclusive date objects):
      1. Custom Calendar_Events rows (visits, calls, pinned/completed retainer visits, tastings, blocks)
      2. Phase 3 Project Checklist Stages (with explicit Target_Date) + Kickoff markers (if Start_Date set & no dated stages)
      3. Phase 3 Project Checklist Target Launch Dates
      4. Recurring Monthly Food Safety Retainer visits from Signed/Active RETAINER proposals (auto-deduplicated against Source_Key)
      5. Optional KE_SHARED Pending Receivables / PDC Due Dates
    """
    start_iso = range_start.strftime('%Y-%m-%d')
    end_iso = range_end.strftime('%Y-%m-%d')
    events = []

    # Track pinned/overridden recurring retainer occurrences so virtual duplicates are suppressed
    cur.execute("SELECT Source_Key FROM Calendar_Events WHERE TRIM(COALESCE(Source_Key, '')) != ''")
    pinned_source_keys = {r['Source_Key'] for r in cur.fetchall()}

    # ------------------------------------------------------------------
    # 1. CUSTOM CALENDAR EVENTS (Full CRUD)
    # ------------------------------------------------------------------
    cur.execute("""
        SELECT * FROM Calendar_Events
        WHERE Event_Date >= ? AND Event_Date <= ?
        ORDER BY Event_Date ASC, CASE WHEN TRIM(COALESCE(Start_Time, '')) = '' THEN '23:59' ELSE Start_Time END ASC, Event_ID ASC
    """, (start_iso, end_iso))
    for r in cur.fetchall():
        d = dict(r)
        etype = _clean_text(d.get('Event_Type'), 'SITE_VISIT').upper()
        st_lbl = _clean_text(d.get('Status'), 'Scheduled')
        t_start = _fmt_time_12h(d.get('Start_Time'))
        t_end = _fmt_time_12h(d.get('End_Time'))
        time_str = f"{t_start} - {t_end}" if (t_start and t_end) else (t_start or 'All Day')

        color_key = 'blue'
        if etype == 'RETAINER_AUDIT':
            color_key = 'amber'
        elif etype == 'TRAINING_EXTRA':
            color_key = 'crimson'
        elif etype == 'TASTING_RD':
            color_key = 'purple'
        elif etype == 'INTERNAL_BLOCK':
            color_key = 'slate'
        if st_lbl == 'Completed':
            color_key = 'emerald'
        elif st_lbl == 'Cancelled':
            color_key = 'muted'

        link_url = ''
        link_label = ''
        if _clean_text(d.get('Linked_Project_ID'), ''):
            link_url = f"/consultancy/checklists/{d['Linked_Project_ID']}"
            link_label = 'Open Checklist'
        elif _clean_text(d.get('Linked_Proposal_ID'), ''):
            link_url = '/consultancy/proposals'
            link_label = 'View Proposal'

        events.append({
            'uid': f"EVT::{d['Event_ID']}",
            'event_id': d['Event_ID'],
            'source': 'CUSTOM_EVENT',
            'source_label': CUSTOM_EVENT_TYPES.get(etype, 'Custom Event'),
            'event_type': etype,
            'date': d['Event_Date'],
            'start_time': _clean_text(d.get('Start_Time'), ''),
            'end_time': _clean_text(d.get('End_Time'), ''),
            'time_label': time_str,
            'title': d['Title'],
            'client_name': _clean_text(d.get('Client_Name'), ''),
            'location': _clean_text(d.get('Location'), ''),
            'assigned_partner': _clean_text(d.get('Assigned_Partner'), 'Both Partners'),
            'status': st_lbl,
            'notes': _clean_text(d.get('Notes'), ''),
            'color_key': color_key,
            'editable': True,
            'is_retainer_virtual': False,
            'source_key': _clean_text(d.get('Source_Key'), ''),
            'linked_project_id': _clean_text(d.get('Linked_Project_ID'), ''),
            'linked_proposal_id': _clean_text(d.get('Linked_Proposal_ID'), ''),
            'link_url': link_url,
            'link_label': link_label,
            'is_internal': (etype == 'INTERNAL_BLOCK'),
        })

    # ------------------------------------------------------------------
    # 2 & 3. PROJECT CHECKLIST TRAINING DAYS & TARGET LAUNCH DATES
    # ------------------------------------------------------------------
    cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='Checklist_Projects'")
    if cur.fetchone():
        cur.execute("""
            SELECT s.Stage_ID, s.Project_ID, s.Stage_Phase, s.Stage_Label, s.Stage_Title,
                   s.Target_Date, s.Notes AS Stage_Notes,
                   p.Project_Code, p.Project_Title, p.Client_Name, p.Client_Address, p.Status AS Project_Status
            FROM Checklist_Stages s
            JOIN Checklist_Projects p ON p.Project_ID = s.Project_ID
            WHERE TRIM(COALESCE(s.Target_Date, '')) != ''
              AND s.Target_Date >= ? AND s.Target_Date <= ?
            ORDER BY s.Target_Date ASC, s.Sort_Order ASC
        """, (start_iso, end_iso))

        for r in cur.fetchall():
            d = dict(r)
            sphase = _clean_text(d.get('Stage_Phase'), 'TRAINING_DAY').upper()
            p_status = _clean_text(d.get('Project_Status'), 'Pre-Opening')
            c_key = 'crimson'
            lbl_type = 'Training Day'
            if sphase == 'PRE_OPENING':
                c_key = 'amber'
                lbl_type = 'Pre-Opening Gate'
            elif sphase == 'REST_DAY':
                c_key = 'slate'
                lbl_type = 'Rest / Reset Day'
            elif sphase == 'HANDOVER':
                c_key = 'emerald'
                lbl_type = 'Launch & Handover'

            events.append({
                'uid': f"STG::{d['Stage_ID']}",
                'event_id': '',
                'source': 'CHECKLIST_STAGE',
                'source_label': lbl_type,
                'event_type': sphase,
                'date': d['Target_Date'][:10],
                'start_time': '10:00' if sphase in ('TRAINING_DAY', 'HANDOVER') else '',
                'end_time': '18:00' if sphase in ('TRAINING_DAY', 'HANDOVER') else '',
                'time_label': '10:00 AM - 6:00 PM' if sphase in ('TRAINING_DAY', 'HANDOVER') else 'All Day',
                'title': f"{d['Client_Name']} — {d['Stage_Label']}: {d['Stage_Title']}",
                'client_name': d['Client_Name'],
                'location': _clean_text(d.get('Client_Address'), ''),
                'assigned_partner': 'Both Partners',
                'status': 'Completed' if p_status == 'Completed' else 'Scheduled',
                'notes': _clean_text(d.get('Stage_Notes'), '') or f"From Project Checklist {d['Project_Code']}",
                'color_key': c_key,
                'editable': False,
                'is_retainer_virtual': False,
                'source_key': '',
                'linked_project_id': d['Project_ID'],
                'linked_proposal_id': '',
                'link_url': f"/consultancy/checklists/{d['Project_ID']}",
                'link_label': 'Open Checklist',
                'is_internal': False,
            })

        # Target Launch Dates & Undated Kickoff Start Dates
        cur.execute("""
            SELECT p.*,
                   (SELECT COUNT(*) FROM Checklist_Stages cs WHERE cs.Project_ID = p.Project_ID AND TRIM(COALESCE(cs.Target_Date, '')) != '') AS Dated_Stages
            FROM Checklist_Projects p
            ORDER BY p.Project_ID DESC
        """)
        for r in cur.fetchall():
            p = dict(r)
            launch_d = _parse_iso_date(p.get('Target_Launch_Date'))
            if launch_d and range_start <= launch_d <= range_end:
                events.append({
                    'uid': f"LAUNCH::{p['Project_ID']}",
                    'event_id': '',
                    'source': 'CHECKLIST_LAUNCH',
                    'source_label': 'Target Store Launch',
                    'event_type': 'TARGET_LAUNCH',
                    'date': launch_d.strftime('%Y-%m-%d'),
                    'start_time': '',
                    'end_time': '',
                    'time_label': 'Milestone',
                    'title': f"TARGET LAUNCH: {p['Client_Name']} ({p['Project_Code']})",
                    'client_name': p['Client_Name'],
                    'location': _clean_text(p.get('Client_Address'), ''),
                    'assigned_partner': 'Both Partners',
                    'status': 'Completed' if p.get('Status') == 'Completed' else 'Confirmed',
                    'notes': _clean_text(p.get('Notes'), '') or f"Planned {p.get('Planned_Training_Days', 10)}-day opening program.",
                    'color_key': 'emerald',
                    'editable': False,
                    'is_retainer_virtual': False,
                    'source_key': '',
                    'linked_project_id': p['Project_ID'],
                    'linked_proposal_id': _clean_text(p.get('Linked_Proposal_ID'), ''),
                    'link_url': f"/consultancy/checklists/{p['Project_ID']}",
                    'link_label': 'Open Checklist',
                    'is_internal': False,
                })

            start_d = _parse_iso_date(p.get('Start_Date'))
            if start_d and int(p.get('Dated_Stages') or 0) == 0 and range_start <= start_d <= range_end:
                events.append({
                    'uid': f"START::{p['Project_ID']}",
                    'event_id': '',
                    'source': 'CHECKLIST_STAGE',
                    'source_label': 'Training Kickoff',
                    'event_type': 'TRAINING_DAY',
                    'date': start_d.strftime('%Y-%m-%d'),
                    'start_time': '10:00',
                    'end_time': '18:00',
                    'time_label': 'Kickoff',
                    'title': f"Training Kickoff: {p['Client_Name']} ({p.get('Planned_Training_Days', 10)}d)",
                    'client_name': p['Client_Name'],
                    'location': _clean_text(p.get('Client_Address'), ''),
                    'assigned_partner': 'Both Partners',
                    'status': 'Scheduled',
                    'notes': 'Set individual stage dates inside Project Checklists to map every day on the calendar.',
                    'color_key': 'crimson',
                    'editable': False,
                    'is_retainer_virtual': False,
                    'source_key': '',
                    'linked_project_id': p['Project_ID'],
                    'linked_proposal_id': _clean_text(p.get('Linked_Proposal_ID'), ''),
                    'link_url': f"/consultancy/checklists/{p['Project_ID']}",
                    'link_label': 'Assign Day Dates',
                    'is_internal': False,
                })

    # ------------------------------------------------------------------
    # 4. RECURRING MONTHLY FOOD SAFETY RETAINER VISITS (Phase 2A)
    # ------------------------------------------------------------------
    cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='Consultancy_Proposals'")
    if cur.fetchone():
        cur.execute("""
            SELECT Proposal_ID, Proposal_Code, Title, Client_Company, Client_Rep, Client_Address,
                   Secondary_Address, Status, Effective_Date, Issue_Date, Retainer_Term_Months
            FROM Consultancy_Proposals
            WHERE UPPER(COALESCE(Engagement_Type, 'ONE_TIME')) = 'RETAINER'
              AND Status IN ('Signed', 'Active')
            ORDER BY Proposal_ID ASC
        """)
        for r in cur.fetchall():
            pr = dict(r)
            base_dt = _parse_iso_date(pr.get('Effective_Date')) or _parse_iso_date(pr.get('Issue_Date'))
            if not base_dt:
                continue
            term_m = max(1, min(60, int(pr.get('Retainer_Term_Months') or 12)))
            loc_str = _clean_text(pr.get('Client_Address'), '')
            sec_addr = _clean_text(pr.get('Secondary_Address'), '')
            if sec_addr:
                loc_str = f"{loc_str} + {sec_addr}" if loc_str else sec_addr

            for m_idx in range(term_m):
                occ_dt = _add_months_clamped(base_dt, m_idx)
                if occ_dt < range_start or occ_dt > range_end:
                    continue
                month_key = occ_dt.strftime('%Y-%m')
                s_key = f"RETAINER::{pr['Proposal_ID']}::{month_key}"
                if s_key in pinned_source_keys:
                    # Already pinned/edited/completed in Calendar_Events — do not duplicate!
                    continue

                visit_label = 'Month 1 FSMS Setup & Initial Audit' if m_idx == 0 else f"Month {m_idx + 1} Food Safety Retainer Visit"
                events.append({
                    'uid': f"RET::{pr['Proposal_ID']}::{m_idx + 1}",
                    'event_id': '',
                    'source': 'RETAINER_RECURRING',
                    'source_label': 'Retainer Audit (Auto)',
                    'event_type': 'RETAINER_AUDIT',
                    'date': occ_dt.strftime('%Y-%m-%d'),
                    'start_time': '10:00',
                    'end_time': '14:00',
                    'time_label': 'Recurring Monthly',
                    'title': f"{pr['Client_Company']} — {visit_label}",
                    'client_name': pr['Client_Company'],
                    'location': loc_str,
                    'assigned_partner': 'Jake',
                    'status': 'Scheduled',
                    'notes': f"Auto-projected from Retainer Contract {pr['Proposal_Code']} (Month {m_idx + 1} of {term_m}). Pin to reschedule or log completion.",
                    'color_key': 'amber',
                    'editable': False,
                    'is_retainer_virtual': True,
                    'source_key': s_key,
                    'linked_project_id': '',
                    'linked_proposal_id': pr['Proposal_ID'],
                    'link_url': '/consultancy/proposals',
                    'link_label': 'View Retainer',
                    'is_internal': False,
                })

    # ------------------------------------------------------------------
    # 5. OPTIONAL KE_SHARED PENDING RECEIVABLES / PDC DUE DATES
    #    (Strictly KE_SHARED — never exposes private solo ledger records)
    # ------------------------------------------------------------------
    if include_pdc:
        cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='Fund_Receivables'")
        if cur.fetchone():
            cur.execute("""
                SELECT Receivable_ID, Proposal_Code, Client_Name, Label, Due_Date, Amount, Payment_Method, Check_Number, Status
                FROM Fund_Receivables
                WHERE Ledger_Scope = 'KE_SHARED'
                  AND Status IN ('Pending', 'Deposited', 'Bounced')
                  AND TRIM(COALESCE(Due_Date, '')) != ''
                  AND Due_Date >= ? AND Due_Date <= ?
                ORDER BY Due_Date ASC, Receivable_ID ASC
            """, (start_iso, end_iso))
            for r in cur.fetchall():
                ar = dict(r)
                amt = float(ar.get('Amount') or 0.0)
                chk = f" #{ar['Check_Number']}" if _clean_text(ar.get('Check_Number'), '') else ''
                events.append({
                    'uid': f"AR::{ar['Receivable_ID']}",
                    'event_id': '',
                    'source': 'KE_PDC_DUE',
                    'source_label': 'KE Shared PDC / AR',
                    'event_type': 'KE_PDC_DUE',
                    'date': ar['Due_Date'][:10],
                    'start_time': '',
                    'end_time': '',
                    'time_label': ar.get('Payment_Method') or 'Due',
                    'title': f"AR Due: {ar['Client_Name']} — {ar['Label']} (PHP {amt:,.0f})",
                    'client_name': ar['Client_Name'],
                    'location': '',
                    'assigned_partner': 'Both Partners',
                    'status': ar['Status'],
                    'notes': f"{ar['Payment_Method']}{chk} ({ar['Receivable_ID']})",
                    'color_key': 'crimson' if ar['Status'] == 'Bounced' else 'purple',
                    'editable': False,
                    'is_retainer_virtual': False,
                    'source_key': '',
                    'linked_project_id': '',
                    'linked_proposal_id': '',
                    'link_url': '/consultancy/funds?scope=KE_SHARED&tab=receivables',
                    'link_label': 'Open Receivables',
                    'is_internal': True,
                })

    # Sort all events chronologically
    events.sort(key=lambda e: (
        e['date'],
        e['start_time'] if e['start_time'] else '99:99',
        e['source'],
        e['title'].lower()
    ))
    return events


def _ics_escape(txt):
    s = _clean_text(txt, '')
    return s.replace('\\', '\\\\').replace(';', '\\;').replace(',', '\\,').replace('\n', '\\n')


def register_calendar_routes(bp):
    """Mounts Phase 3B Shared Client Visit & Training Calendar routes onto consultancy_bp."""
    from routes.consultancy import get_hq_connection, ensure_consultancy_tables, _current_partner, _partner_has_perm

    @bp.route('/calendar', methods=['GET', 'POST'])
    def consultancy_calendar_page():
        ensure_consultancy_tables()
        partner = _current_partner()
        if not partner:
            return redirect('/consultancy/login')
        if not _partner_has_perm(partner, 'calendar'):
            return _redir('/consultancy', error='Access Denied: Your Partner HQ role does not include Shared Calendar.')

        active_month = _clean_text(request.form.get('return_month') or request.args.get('month'), date.today().strftime('%Y-%m'))
        year, month = _parse_month_param(active_month)
        month_iso = f"{year:04d}-{month:02d}"

        active_view = _clean_text(request.form.get('return_view') or request.args.get('view'), 'month').lower()
        if active_view not in ('month', 'agenda'):
            active_view = 'month'

        show_pdc = (_clean_text(request.form.get('return_pdc') or request.args.get('pdc'), 'no').lower() == 'yes') and _partner_has_perm(partner, 'funds')

        conn = get_hq_connection()
        if request.method == 'POST':
            conn.isolation_level = None
            action = _clean_text(request.form.get('action_type'), '')
            now_str = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
            actor = partner['display_name']
            extra_r = {'month': month_iso, 'view': active_view, 'pdc': 'yes' if show_pdc else 'no'}

            try:
                cur = conn.cursor()
                cur.execute("BEGIN IMMEDIATE")

                if action in ('add_event', 'edit_event', 'pin_retainer_visit'):
                    ev_id = _clean_text(request.form.get('event_id'), '')
                    title = _clean_text(request.form.get('title'), '')
                    etype = _clean_text(request.form.get('event_type'), 'SITE_VISIT').upper()
                    if etype not in CUSTOM_EVENT_TYPES:
                        etype = 'SITE_VISIT'
                    ev_date = _clean_text(request.form.get('event_date'), '')
                    st_time = _clean_text(request.form.get('start_time'), '')
                    en_time = _clean_text(request.form.get('end_time'), '')
                    client_nm = _clean_text(request.form.get('client_name'), '')
                    loc = _clean_text(request.form.get('location'), '')
                    assigned = _clean_text(request.form.get('assigned_partner'), 'Both Partners') or 'Both Partners'
                    status = _clean_text(request.form.get('status'), 'Scheduled')
                    if status not in EVENT_STATUSES:
                        status = 'Scheduled'
                    linked_proj = _clean_text(request.form.get('linked_project_id'), '')
                    linked_prop = _clean_text(request.form.get('linked_proposal_id'), '')
                    source_key = _clean_text(request.form.get('source_key'), '')
                    notes = (request.form.get('notes') or '').strip()

                    parsed_d = _parse_iso_date(ev_date)
                    if not title or not parsed_d:
                        conn.execute("ROLLBACK")
                        return _redir('/consultancy/calendar', error='Event Title and a valid Date (YYYY-MM-DD) are required.', extra=extra_r)
                    ev_date = parsed_d.strftime('%Y-%m-%d')

                    if action == 'edit_event':
                        cur.execute("SELECT Event_ID FROM Calendar_Events WHERE Event_ID = ?", (ev_id,))
                        if not cur.fetchone():
                            conn.execute("ROLLBACK")
                            return _redir('/consultancy/calendar', error='Calendar event not found.', extra=extra_r)
                        cur.execute("""
                            UPDATE Calendar_Events
                            SET Title = ?, Event_Type = ?, Event_Date = ?, Start_Time = ?, End_Time = ?,
                                Client_Name = ?, Location = ?, Assigned_Partner = ?, Status = ?,
                                Linked_Project_ID = ?, Linked_Proposal_ID = ?, Notes = ?,
                                Updated_By = ?, Updated_At = ?
                            WHERE Event_ID = ?
                        """, (
                            title, etype, ev_date, st_time, en_time,
                            client_nm, loc, assigned, status,
                            linked_proj, linked_prop, notes,
                            actor, now_str, ev_id
                        ))
                        msg = f"Updated calendar event '{title}' ({ev_date})."
                    else:
                        # Avoid duplicate Source_Key if pinning a recurring retainer occurrence twice
                        if source_key:
                            cur.execute("SELECT Event_ID FROM Calendar_Events WHERE Source_Key = ?", (source_key,))
                            ex_sk = cur.fetchone()
                            if ex_sk:
                                cur.execute("""
                                    UPDATE Calendar_Events
                                    SET Title = ?, Event_Type = ?, Event_Date = ?, Start_Time = ?, End_Time = ?,
                                        Client_Name = ?, Location = ?, Assigned_Partner = ?, Status = ?,
                                        Linked_Project_ID = ?, Linked_Proposal_ID = ?, Notes = ?,
                                        Updated_By = ?, Updated_At = ?
                                    WHERE Event_ID = ?
                                """, (
                                    title, etype, ev_date, st_time, en_time,
                                    client_nm, loc, assigned, status,
                                    linked_proj, linked_prop, notes,
                                    actor, now_str, ex_sk['Event_ID']
                                ))
                                conn.execute("COMMIT")
                                extra_r['month'] = ev_date[:7]
                                return _redir('/consultancy/calendar', msg=f"Updated pinned retainer visit '{title}' ({ev_date}).", extra=extra_r)

                        new_id = _next_seq_id(cur, 'Calendar_Events', 'Event_ID', 'EVT-', pad=4)
                        cur.execute("""
                            INSERT INTO Calendar_Events (
                                Event_ID, Title, Event_Type, Event_Date, Start_Time, End_Time,
                                Client_Name, Location, Assigned_Partner, Status,
                                Linked_Project_ID, Linked_Proposal_ID, Source_Key, Notes,
                                Created_By, Updated_By, Created_At, Updated_At
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """, (
                            new_id, title, etype, ev_date, st_time, en_time,
                            client_nm, loc, assigned, status,
                            linked_proj, linked_prop, source_key, notes,
                            actor, actor, now_str, now_str
                        ))
                        msg = (
                            f"Confirmed & pinned retainer visit '{title}' on {ev_date}."
                            if action == 'pin_retainer_visit'
                            else f"Scheduled '{title}' ({new_id}) on {ev_date}."
                        )

                    conn.execute("COMMIT")
                    extra_r['month'] = ev_date[:7]
                    return _redir('/consultancy/calendar', msg=msg, extra=extra_r)

                elif action == 'quick_status':
                    ev_id = _clean_text(request.form.get('event_id'), '')
                    new_st = _clean_text(request.form.get('status'), 'Completed')
                    if new_st not in EVENT_STATUSES:
                        new_st = 'Completed'
                    cur.execute(
                        "UPDATE Calendar_Events SET Status = ?, Updated_By = ?, Updated_At = ? WHERE Event_ID = ?",
                        (new_st, actor, now_str, ev_id)
                    )
                    conn.execute("COMMIT")
                    return _redir('/consultancy/calendar', msg=f"Marked event {ev_id} as {new_st}.", extra=extra_r)

                elif action == 'delete_event':
                    ev_id = _clean_text(request.form.get('event_id'), '')
                    cur.execute("SELECT Title FROM Calendar_Events WHERE Event_ID = ?", (ev_id,))
                    row = cur.fetchone()
                    if not row:
                        conn.execute("ROLLBACK")
                        return _redir('/consultancy/calendar', error='Calendar event not found.', extra=extra_r)
                    cur.execute("DELETE FROM Calendar_Events WHERE Event_ID = ?", (ev_id,))
                    conn.execute("COMMIT")
                    return _redir('/consultancy/calendar', msg=f"Removed event '{row['Title']}'.", alert_type='warning', extra=extra_r)

                conn.execute("ROLLBACK")
                return _redir('/consultancy/calendar', error=f"Unsupported calendar action: {action}", extra=extra_r)
            except Exception as exc:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass
                return _redir('/consultancy/calendar', error=f"Calendar error: {str(exc)}", extra=extra_r)
            finally:
                conn.close()

        # GET: Build Monthly Grid (Sunday-first, PH standard) + Agenda + Upcoming 14 Days
        pycal.setfirstweekday(pycal.SUNDAY)
        cal_obj = pycal.Calendar(firstweekday=pycal.SUNDAY)
        month_weeks_dates = cal_obj.monthdatescalendar(year, month)

        grid_start = month_weeks_dates[0][0]
        grid_end = month_weeks_dates[-1][-1]
        today_dt = date.today()
        upcoming_end = today_dt + timedelta(days=14)

        fetch_start = min(grid_start, today_dt)
        fetch_end = max(grid_end, upcoming_end)

        conn = get_hq_connection()
        try:
            cur = conn.cursor()
            all_range_events = _collect_calendar_events(cur, fetch_start, fetch_end, include_pdc=show_pdc)

            # Active checklists & proposals for optional linking in the Add/Edit Event modal
            checklist_options = []
            cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='Checklist_Projects'")
            if cur.fetchone():
                cur.execute("SELECT Project_ID, Project_Code, Client_Name, Project_Title FROM Checklist_Projects ORDER BY Project_ID DESC")
                checklist_options = [dict(r) for r in cur.fetchall()]

            proposal_options = []
            cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='Consultancy_Proposals'")
            if cur.fetchone():
                cur.execute("SELECT Proposal_ID, Proposal_Code, Client_Company, Engagement_Type, Status FROM Consultancy_Proposals ORDER BY Proposal_ID DESC")
                proposal_options = [dict(r) for r in cur.fetchall()]

            # Partner options (default + active partner display names)
            partner_options = list(DEFAULT_PARTNER_OPTIONS)
            cur.execute("SELECT Display_Name FROM Partner_Users WHERE Active = 'Yes' ORDER BY Partner_ID ASC")
            for r in cur.fetchall():
                dn = _clean_text(r['Display_Name'], '')
                if dn and dn not in partner_options:
                    partner_options.append(dn)
        finally:
            conn.close()

        # Split events into grid events, strict current-month events, and upcoming 14-day events
        month_prefix = f"{year:04d}-{month:02d}-"
        events_by_date = {}
        events_map = {}
        month_events = []
        upcoming_events = []

        today_iso = today_dt.strftime('%Y-%m-%d')
        upcoming_end_iso = upcoming_end.strftime('%Y-%m-%d')

        for ev in all_range_events:
            events_map[ev['uid']] = ev
            events_by_date.setdefault(ev['date'], []).append(ev)
            if ev['date'].startswith(month_prefix):
                month_events.append(ev)
            if today_iso <= ev['date'] <= upcoming_end_iso and ev['status'] != 'Cancelled':
                upcoming_events.append(ev)

        # Build calendar weeks structure
        calendar_weeks = []
        for wk in month_weeks_dates:
            wk_cells = []
            for d_obj in wk:
                d_iso = d_obj.strftime('%Y-%m-%d')
                wk_cells.append({
                    'iso': d_iso,
                    'day_num': d_obj.day,
                    'in_month': (d_obj.month == month),
                    'is_today': (d_obj == today_dt),
                    'day_events': events_by_date.get(d_iso, []),
                })
            calendar_weeks.append(wk_cells)

        # Group current-month events by date for Agenda view
        agenda_days = []
        seen_dates = []
        month_by_date = {}
        for ev in month_events:
            d_iso = ev['date']
            if d_iso not in month_by_date:
                month_by_date[d_iso] = []
                seen_dates.append(d_iso)
            month_by_date[d_iso].append(ev)
        for d_iso in seen_dates:
            dt_o = _parse_iso_date(d_iso)
            agenda_days.append({
                'iso': d_iso,
                'weekday': dt_o.strftime('%A') if dt_o else '',
                'pretty_date': dt_o.strftime('%B %d, %Y') if dt_o else d_iso,
                'is_today': (d_iso == today_iso),
                'day_events': month_by_date[d_iso],
            })

        # KPI counts for the visible month
        kpis = {
            'month_total': len(month_events),
            'training_days': sum(1 for e in month_events if e['source'] == 'CHECKLIST_STAGE' or e['event_type'] == 'TRAINING_EXTRA'),
            'retainer_visits': sum(1 for e in month_events if e['source'] == 'RETAINER_RECURRING' or e['event_type'] == 'RETAINER_AUDIT'),
            'site_visits_calls': sum(1 for e in month_events if e['source'] == 'CUSTOM_EVENT' and e['event_type'] in ('SITE_VISIT', 'CLIENT_CALL', 'TASTING_RD')),
            'launches': sum(1 for e in month_events if e['source'] == 'CHECKLIST_LAUNCH'),
            'upcoming_14d': len(upcoming_events),
        }

        prev_y, prev_m = _shift_month(year, month, -1)
        next_y, next_m = _shift_month(year, month, 1)

        return render_template(
            'consultancy_calendar.html',
            partner=partner,
            active_nav='calendar',
            active_view=active_view,
            show_pdc=show_pdc,
            year=year,
            month=month,
            month_iso=month_iso,
            month_label=f"{pycal.month_name[month]} {year}",
            prev_month=f"{prev_y:04d}-{prev_m:02d}",
            next_month=f"{next_y:04d}-{next_m:02d}",
            today_iso=today_iso,
            today_month=today_dt.strftime('%Y-%m'),
            calendar_weeks=calendar_weeks,
            agenda_days=agenda_days,
            upcoming_events=upcoming_events,
            events_map=events_map,
            kpis=kpis,
            custom_event_types=CUSTOM_EVENT_TYPES,
            source_labels=ALL_SOURCE_LABELS,
            event_statuses=EVENT_STATUSES,
            partner_options=partner_options,
            checklist_options=checklist_options,
            proposal_options=proposal_options,
            msg=request.args.get('msg', ''),
            alert_type=request.args.get('alert_type', 'success'),
            error_msg=request.args.get('error', '')
        )

    # ==========================================================================
    # PRINTABLE A4 MONTHLY SCHEDULE / AGENDA BRIEFING
    # ==========================================================================
    @bp.route('/calendar/print')
    def print_consultancy_calendar():
        ensure_consultancy_tables()
        partner = _current_partner()
        if not partner:
            return redirect('/consultancy/login')
        if not _partner_has_perm(partner, 'calendar'):
            return _redir('/consultancy', error='Access Denied: Your Partner HQ role does not include Shared Calendar.')

        year, month = _parse_month_param(request.args.get('month'))
        month_iso = f"{year:04d}-{month:02d}"
        show_pdc = (_clean_text(request.args.get('pdc'), 'no').lower() == 'yes') and _partner_has_perm(partner, 'funds')
        partner_filter = _clean_text(request.args.get('partner_filter'), 'ALL')
        client_safe = (_clean_text(request.args.get('client_safe'), 'no').lower() == 'yes')

        first_day = date(year, month, 1)
        last_day = date(year, month, pycal.monthrange(year, month)[1])

        conn = get_hq_connection()
        try:
            cur = conn.cursor()
            month_events = _collect_calendar_events(cur, first_day, last_day, include_pdc=(show_pdc and not client_safe))
        finally:
            conn.close()

        filtered = []
        for ev in month_events:
            if client_safe and ev.get('is_internal'):
                continue
            if partner_filter != 'ALL':
                ap = ev.get('assigned_partner', '')
                if ap != partner_filter and ap != 'Both Partners':
                    continue
            filtered.append(ev)

        return render_template(
            'consultancy_calendar_print.html',
            partner=partner,
            provider=DEFAULT_PROVIDER_PROFILE,
            month_iso=month_iso,
            month_label=f"{pycal.month_name[month]} {year}",
            partner_filter=partner_filter,
            client_safe=client_safe,
            schedule_events=filtered,
            today_str=datetime.now().strftime('%B %d, %Y')
        )

    # ==========================================================================
    # .ICS CALENDAR FEED EXPORT (FOR GOOGLE CALENDAR / APPLE CALENDAR SYNC)
    # ==========================================================================
    @bp.route('/calendar/export-ics')
    def export_consultancy_calendar_ics():
        ensure_consultancy_tables()
        partner = _current_partner()
        if not partner:
            return redirect('/consultancy/login')
        if not _partner_has_perm(partner, 'calendar'):
            return _redir('/consultancy', error='Access Denied: Your Partner HQ role does not include Shared Calendar.')

        year, month = _parse_month_param(request.args.get('month'))
        month_iso = f"{year:04d}-{month:02d}"
        show_pdc = (_clean_text(request.args.get('pdc'), 'no').lower() == 'yes') and _partner_has_perm(partner, 'funds')

        first_day = date(year, month, 1)
        last_day = date(year, month, pycal.monthrange(year, month)[1])

        conn = get_hq_connection()
        try:
            cur = conn.cursor()
            month_events = _collect_calendar_events(cur, first_day, last_day, include_pdc=show_pdc)
        finally:
            conn.close()

        stamp = datetime.utcnow().strftime('%Y%m%dT%H%M%SZ')
        lines = [
            'BEGIN:VCALENDAR',
            'VERSION:2.0',
            'PRODID:-//Knife and Ember Consultancy HQ//Shared Calendar//EN',
            'CALSCALE:GREGORIAN',
            'METHOD:PUBLISH',
            f'X-WR-CALNAME:Knife & Ember HQ ({month_iso})',
            'X-WR-TIMEZONE:Asia/Manila',
        ]

        for ev in month_events:
            if ev.get('status') == 'Cancelled':
                continue
            dt_o = _parse_iso_date(ev['date'])
            if not dt_o:
                continue
            safe_uid = re.sub(r'[^A-Za-z0-9._-]', '_', ev['uid']) + '@knifeandember.com'
            lines.append('BEGIN:VEVENT')
            lines.append(f'UID:{safe_uid}')
            lines.append(f'DTSTAMP:{stamp}')

            st_t = _clean_text(ev.get('start_time'), '')
            en_t = _clean_text(ev.get('end_time'), '')
            if re.match(r'^\d{2}:\d{2}$', st_t):
                dt_start_str = f"{dt_o.strftime('%Y%m%d')}T{st_t.replace(':', '')}00"
                if re.match(r'^\d{2}:\d{2}$', en_t) and en_t > st_t:
                    dt_end_str = f"{dt_o.strftime('%Y%m%d')}T{en_t.replace(':', '')}00"
                else:
                    sh = min(23, int(st_t[:2]) + 1)
                    dt_end_str = f"{dt_o.strftime('%Y%m%d')}T{sh:02d}{st_t[3:5]}00"
                lines.append(f'DTSTART;TZID=Asia/Manila:{dt_start_str}')
                lines.append(f'DTEND;TZID=Asia/Manila:{dt_end_str}')
            else:
                next_d = dt_o + timedelta(days=1)
                lines.append(f"DTSTART;VALUE=DATE:{dt_o.strftime('%Y%m%d')}")
                lines.append(f"DTEND;VALUE=DATE:{next_d.strftime('%Y%m%d')}")

            lines.append(f"SUMMARY:{_ics_escape(ev['title'])}")
            desc_parts = [f"Type: {ev['source_label']}", f"Assigned: {ev['assigned_partner']}", f"Status: {ev['status']}"]
            if ev.get('notes'):
                desc_parts.append(f"Notes: {ev['notes']}")
            lines.append(f"DESCRIPTION:{_ics_escape(' | '.join(desc_parts))}")
            if ev.get('location'):
                lines.append(f"LOCATION:{_ics_escape(ev['location'])}")
            lines.append('END:VEVENT')

        lines.append('END:VCALENDAR')
        ics_bytes = ("\r\n".join(lines) + "\r\n").encode('utf-8')
        buf = io.BytesIO(ics_bytes)
        buf.seek(0)
        return send_file(
            buf,
            as_attachment=True,
            download_name=f"knife_and_ember_calendar_{month_iso}.ics",
            mimetype='text/calendar'
        )
