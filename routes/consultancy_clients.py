# routes/consultancy_clients.py - Super-Super Admin Module inside Partner HQ:
# 1. Client Stores & SaaS Tenant Management (provision, 1-click store portal impersonation,
#    password/status/mode updates, DB audit download, and confirmation-gated safe deletion).
# 2. Standalone /admin Support Staff Credential Manager (database-backed hashed Platform_Admins
#    in data/users.db — rotate username/password, add staff logins, toggle Can_Delete_Tenants).
from flask import request, redirect, session, render_template, send_file
from werkzeug.security import generate_password_hash
from datetime import datetime
from urllib.parse import quote
import sqlite3
import os

SUBSCRIPTION_STATUSES = ['Active', 'Trial', 'Suspended', 'Expired']
BUSINESS_MODES = [
    ('hybrid', 'Hybrid (Cafe + Distribution)'),
    ('cafe', 'Cafe / Restaurant POS'),
    ('distribution', 'Distribution / Commissary'),
]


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


def register_client_admin_routes(bp):
    """Mounts Partner HQ Client Stores & Platform Admin Manager routes onto consultancy_bp."""
    from routes.consultancy import ensure_consultancy_tables, _current_partner, _partner_has_perm
    from routes.admin import get_users_db_connection, seed_client_database, normalize_business_mode

    @bp.route('/clients', methods=['GET', 'POST'])
    def consultancy_clients_page():
        ensure_consultancy_tables()
        partner = _current_partner()
        if not partner:
            return redirect('/consultancy/login')

        can_view = _partner_has_perm(partner, 'clients_view') or _partner_has_perm(partner, 'clients_manage')
        can_manage = _partner_has_perm(partner, 'clients_manage')
        can_delete = _partner_has_perm(partner, 'clients_delete')

        if not can_view:
            return _redir('/consultancy', error='Access Denied: Your Partner HQ role does not include Client Stores access.')

        active_tab = _clean_text(request.form.get('return_tab') or request.args.get('tab'), 'stores').lower()
        if active_tab not in ('stores', 'admins'):
            active_tab = 'stores'
        if active_tab == 'admins' and not can_manage:
            active_tab = 'stores'

        if request.method == 'POST':
            action = _clean_text(request.form.get('action_type'), '')
            now_str = datetime.now().strftime('%Y-%m-%d %H:%M:%S')

            # --------------------------------------------------------------
            # CLIENT TENANT PROVISIONING & MANAGEMENT
            # --------------------------------------------------------------
            if action == 'create_client':
                if not can_manage:
                    return _redir('/consultancy/clients', error='Permission Denied: You cannot provision new client stores.')

                raw_u = _clean_text(request.form.get('username'), '').lower()
                clean_u = "".join(c for c in raw_u if c.isalnum() or c in ('_', '-'))
                pwd = _clean_text(request.form.get('password'), '')
                status = _clean_text(request.form.get('status'), 'Active') or 'Active'
                b_mode = normalize_business_mode(request.form.get('business_mode'), 'hybrid')

                if not clean_u or len(pwd) < 4:
                    return _redir('/consultancy/clients', error='Store slug (letters/numbers) and a password (min 4 chars) are required.')

                conn = get_users_db_connection()
                try:
                    cur = conn.cursor()
                    cur.execute("SELECT 1 FROM users WHERE LOWER(username) = ?", (clean_u,))
                    if cur.fetchone():
                        return _redir('/consultancy/clients', error=f"Client store '{clean_u}' already exists.")
                    client_db_path = f"data/client_{clean_u}.db"
                    cur.execute(
                        "INSERT INTO users (username, password, database_file, subscription_status, business_mode) VALUES (?, ?, ?, ?, ?)",
                        (clean_u, pwd, client_db_path, status, b_mode)
                    )
                    conn.commit()
                finally:
                    conn.close()

                seed_client_database(client_db_path, clean_u, business_mode=b_mode)
                return _redir('/consultancy/clients', msg=f"Provisioned new client store '{clean_u}' ({b_mode.upper()} mode).")

            elif action == 'update_client':
                if not can_manage:
                    return _redir('/consultancy/clients', error='Permission Denied: You cannot modify client store settings.')

                uname = _clean_text(request.form.get('username'), '').lower()
                new_pwd = _clean_text(request.form.get('new_password'), '')
                new_status = _clean_text(request.form.get('new_status'), '')
                new_mode_raw = _clean_text(request.form.get('new_business_mode'), '')

                if not uname:
                    return _redir('/consultancy/clients', error='Missing store username.')

                updates = []
                params = []
                if new_pwd:
                    updates.append("password = ?")
                    params.append(new_pwd)
                if new_status:
                    updates.append("subscription_status = ?")
                    params.append(new_status)
                if new_mode_raw:
                    updates.append("business_mode = ?")
                    params.append(normalize_business_mode(new_mode_raw, 'hybrid'))

                if updates:
                    conn = get_users_db_connection()
                    try:
                        params.append(uname)
                        conn.execute(f"UPDATE users SET {', '.join(updates)} WHERE LOWER(username) = ?", tuple(params))
                        conn.commit()
                    finally:
                        conn.close()

                    if session.get('logged_in_user') == uname and new_mode_raw:
                        session['business_mode'] = normalize_business_mode(new_mode_raw, 'hybrid')

                return _redir('/consultancy/clients', msg=f"Updated client store '{uname}'.")

            elif action == 'delete_client':
                if not can_delete:
                    return _redir('/consultancy/clients', error='Permission Denied: Only Super Admins with Delete Tenant rights can purge a store.')

                uname = _clean_text(request.form.get('username'), '').lower()
                confirm_slug = _clean_text(request.form.get('confirm_username'), '').lower()

                if uname == 'bakery':
                    return _redir('/consultancy/clients', error="System Protection: Cannot delete the core default demo account ('bakery').")
                if not uname or confirm_slug != uname:
                    return _redir('/consultancy/clients', error=f"Deletion cancelled: You must type '{uname}' exactly to confirm.")

                conn = get_users_db_connection()
                try:
                    cur = conn.cursor()
                    cur.execute("SELECT database_file FROM users WHERE LOWER(username) = ?", (uname,))
                    row = cur.fetchone()
                    if not row:
                        return _redir('/consultancy/clients', error=f"Client store '{uname}' not found.")
                    db_file = row[0]
                    if db_file and os.path.exists(db_file):
                        try:
                            os.remove(db_file)
                        except Exception:
                            pass
                    cur.execute("DELETE FROM users WHERE LOWER(username) = ?", (uname,))
                    conn.commit()
                finally:
                    conn.close()

                return _redir('/consultancy/clients', msg=f"Permanently purged client store '{uname}' and its database.", alert_type='warning')

            # --------------------------------------------------------------
            # STANDALONE /admin SUPPORT CREDENTIALS MANAGEMENT
            # --------------------------------------------------------------
            elif action in ('add_platform_admin', 'edit_platform_admin', 'toggle_platform_admin', 'delete_platform_admin'):
                if not can_manage:
                    return _redir('/consultancy/clients', error='Permission Denied: You cannot manage standalone /admin credentials.', extra={'tab': 'stores'})

                conn = get_users_db_connection()
                conn.row_factory = sqlite3.Row
                try:
                    cur = conn.cursor()

                    if action == 'add_platform_admin':
                        raw_u = _clean_text(request.form.get('admin_username'), '').lower()
                        uname = "".join(c for c in raw_u if c.isalnum() or c in ('_', '-', '.'))
                        dname = _clean_text(request.form.get('display_name'), '')
                        rlabel = _clean_text(request.form.get('role_label'), 'Client Support Staff') or 'Client Support Staff'
                        pwd = request.form.get('password') or ''
                        can_del = 1 if request.form.get('can_delete_tenants') == 'yes' else 0

                        if not uname or not dname or len(pwd) < 6:
                            return _redir('/consultancy/clients', error='Username, Display Name, and password (min 6 chars) are required.', extra={'tab': 'admins'})

                        cur.execute("SELECT Admin_ID FROM Platform_Admins WHERE LOWER(Username) = ?", (uname,))
                        if cur.fetchone():
                            return _redir('/consultancy/clients', error=f"Platform admin username '{uname}' already exists.", extra={'tab': 'admins'})

                        aid = _next_seq_id(cur, 'Platform_Admins', 'Admin_ID', 'ADM-', pad=3)
                        cur.execute("""
                            INSERT INTO Platform_Admins (
                                Admin_ID, Username, Display_Name, Role_Label, Password_Hash,
                                Can_Delete_Tenants, Active, Last_Login, Created_At, Updated_At
                            ) VALUES (?, ?, ?, ?, ?, ?, 'Yes', '', ?, ?)
                        """, (aid, uname, dname, rlabel, generate_password_hash(pwd), can_del, now_str, now_str))
                        conn.commit()
                        return _redir('/consultancy/clients', msg=f"Created standalone /admin login '@{uname}' ({aid}).", extra={'tab': 'admins'})

                    elif action == 'edit_platform_admin':
                        aid = _clean_text(request.form.get('admin_id'), '')
                        raw_u = _clean_text(request.form.get('admin_username'), '').lower()
                        uname = "".join(c for c in raw_u if c.isalnum() or c in ('_', '-', '.'))
                        dname = _clean_text(request.form.get('display_name'), '')
                        rlabel = _clean_text(request.form.get('role_label'), 'Client Support Staff') or 'Client Support Staff'
                        new_pwd = request.form.get('new_password') or ''
                        can_del = 1 if request.form.get('can_delete_tenants') == 'yes' else 0

                        if not aid or not uname or not dname:
                            return _redir('/consultancy/clients', error='Admin ID, Username, and Display Name are required.', extra={'tab': 'admins'})
                        if new_pwd and len(new_pwd) < 6:
                            return _redir('/consultancy/clients', error='New password must be at least 6 characters (or leave blank to keep existing).', extra={'tab': 'admins'})

                        cur.execute("SELECT Admin_ID FROM Platform_Admins WHERE LOWER(Username) = ? AND Admin_ID != ?", (uname, aid))
                        if cur.fetchone():
                            return _redir('/consultancy/clients', error=f"Username '@{uname}' is already used by another /admin account.", extra={'tab': 'admins'})

                        if new_pwd:
                            cur.execute("""
                                UPDATE Platform_Admins
                                SET Username = ?, Display_Name = ?, Role_Label = ?, Password_Hash = ?,
                                    Can_Delete_Tenants = ?, Updated_At = ?
                                WHERE Admin_ID = ?
                            """, (uname, dname, rlabel, generate_password_hash(new_pwd), can_del, now_str, aid))
                            msg = f"Updated '@{uname}' and rotated /admin password."
                        else:
                            cur.execute("""
                                UPDATE Platform_Admins
                                SET Username = ?, Display_Name = ?, Role_Label = ?,
                                    Can_Delete_Tenants = ?, Updated_At = ?
                                WHERE Admin_ID = ?
                            """, (uname, dname, rlabel, can_del, now_str, aid))
                            msg = f"Updated /admin account '@{uname}'."
                        conn.commit()
                        return _redir('/consultancy/clients', msg=msg, extra={'tab': 'admins'})

                    elif action == 'toggle_platform_admin':
                        aid = _clean_text(request.form.get('admin_id'), '')
                        cur.execute("SELECT Username, Active FROM Platform_Admins WHERE Admin_ID = ?", (aid,))
                        row = cur.fetchone()
                        if not row:
                            return _redir('/consultancy/clients', error='Platform admin account not found.', extra={'tab': 'admins'})
                        new_state = 'No' if _clean_text(row['Active'], 'Yes').upper() == 'YES' else 'Yes'
                        cur.execute("UPDATE Platform_Admins SET Active = ?, Updated_At = ? WHERE Admin_ID = ?", (new_state, now_str, aid))
                        conn.commit()
                        return _redir(
                            '/consultancy/clients',
                            msg=f"Set standalone /admin account '@{row['Username']}' to {'Active' if new_state == 'Yes' else 'Disabled'}.",
                            alert_type='warning',
                            extra={'tab': 'admins'}
                        )

                    elif action == 'delete_platform_admin':
                        aid = _clean_text(request.form.get('admin_id'), '')
                        cur.execute("SELECT Username FROM Platform_Admins WHERE Admin_ID = ?", (aid,))
                        row = cur.fetchone()
                        if not row:
                            return _redir('/consultancy/clients', error='Platform admin account not found.', extra={'tab': 'admins'})
                        cur.execute("DELETE FROM Platform_Admins WHERE Admin_ID = ?", (aid,))
                        conn.commit()
                        return _redir('/consultancy/clients', msg=f"Deleted standalone /admin login '@{row['Username']}'.", alert_type='warning', extra={'tab': 'admins'})
                finally:
                    conn.close()

            return _redir('/consultancy/clients', error=f"Unsupported action: {action}", extra={'tab': active_tab})

        # ------------------------------------------------------------------
        # GET: LOAD ALL CLIENT TENANTS + STANDALONE /admin ACCOUNTS
        # ------------------------------------------------------------------
        conn = get_users_db_connection()
        conn.row_factory = sqlite3.Row
        try:
            cur = conn.cursor()
            cur.execute("SELECT username, password, database_file, subscription_status, business_mode FROM users ORDER BY username ASC")
            raw_tenants = [dict(r) for r in cur.fetchall()]

            cur.execute("SELECT Admin_ID, Username, Display_Name, Role_Label, Can_Delete_Tenants, Active, Last_Login, Created_At, Updated_At FROM Platform_Admins ORDER BY Admin_ID ASC")
            platform_admins = [dict(r) for r in cur.fetchall()]
        finally:
            conn.close()

        tenants = []
        tenants_map = {}
        total_storage_bytes = 0

        for t in raw_tenants:
            uname = _clean_text(t.get('username'), '').lower()
            db_file = _clean_text(t.get('database_file'), '') or f"data/client_{uname}.db"
            size_kb = 0.0
            prod_cnt = 0
            ing_cnt = 0
            staff_cnt = 0
            db_exists = os.path.exists(db_file)

            if db_exists:
                b_sz = os.path.getsize(db_file)
                total_storage_bytes += b_sz
                size_kb = round(b_sz / 1024.0, 1)
                try:
                    c_conn = sqlite3.connect(db_file, timeout=5.0)
                    c_cur = c_conn.cursor()
                    c_cur.execute("SELECT name FROM sqlite_master WHERE type='table'")
                    t_names = {r[0] for r in c_cur.fetchall()}
                    if 'Products' in t_names:
                        c_cur.execute("SELECT COUNT(*) FROM Products")
                        prod_cnt = int(c_cur.fetchone()[0] or 0)
                    if 'Ingredients' in t_names:
                        c_cur.execute("SELECT COUNT(*) FROM Ingredients")
                        ing_cnt = int(c_cur.fetchone()[0] or 0)
                    if 'Staff_Accounts' in t_names:
                        c_cur.execute("SELECT COUNT(*) FROM Staff_Accounts")
                        staff_cnt = int(c_cur.fetchone()[0] or 0)
                    c_conn.close()
                except Exception:
                    pass

            b_mode = normalize_business_mode(t.get('business_mode'), 'hybrid')
            status_v = _clean_text(t.get('subscription_status'), 'Active') or 'Active'
            item = {
                'username': uname,
                'password': t.get('password', ''),
                'database_file': db_file,
                'db_exists': db_exists,
                'status': status_v,
                'business_mode': b_mode,
                'size_kb': size_kb,
                'product_count': prod_cnt,
                'ingredient_count': ing_cnt,
                'staff_count': staff_cnt,
                'search_text': f"{uname} {status_v} {b_mode}".lower(),
            }
            tenants.append(item)
            tenants_map[uname] = {
                'username': uname,
                'status': status_v,
                'business_mode': b_mode,
            }

        admins_map = {a['Admin_ID']: a for a in platform_admins}

        kpis = {
            'total_tenants': len(tenants),
            'active_tenants': sum(1 for x in tenants if x['status'] == 'Active'),
            'total_storage_mb': round(total_storage_bytes / (1024.0 * 1024.0), 2),
            'active_platform_admins': sum(1 for a in platform_admins if _clean_text(a.get('Active'), 'Yes').upper() == 'YES'),
            'total_platform_admins': len(platform_admins),
        }

        return render_template(
            'consultancy_clients.html',
            partner=partner,
            active_nav='clients',
            active_tab=active_tab,
            can_manage=can_manage,
            can_delete=can_delete,
            tenants=tenants,
            tenants_map=tenants_map,
            platform_admins=platform_admins,
            admins_map=admins_map,
            kpis=kpis,
            subscription_statuses=SUBSCRIPTION_STATUSES,
            business_modes=BUSINESS_MODES,
            msg=request.args.get('msg', ''),
            alert_type=request.args.get('alert_type', 'success'),
            error_msg=request.args.get('error', '')
        )

    @bp.route('/clients/impersonate/<username>')
    def partner_impersonate_client(username):
        """1-Click Consultant Store Access from Partner HQ — keeps Partner HQ session intact."""
        ensure_consultancy_tables()
        partner = _current_partner()
        if not partner:
            return redirect('/consultancy/login')

        if not (_partner_has_perm(partner, 'clients_view') or _partner_has_perm(partner, 'clients_manage')):
            return _redir('/consultancy', error='Permission Denied: Your Partner HQ role cannot impersonate client stores.')

        uname = _clean_text(username, '').lower()
        conn = get_users_db_connection()
        try:
            cur = conn.cursor()
            cur.execute("SELECT username, business_mode FROM users WHERE LOWER(username) = ?", (uname,))
            row = cur.fetchone()
        finally:
            conn.close()

        if not row:
            return _redir('/consultancy/clients', error=f"Client store '{uname}' not found.")

        session['logged_in_user'] = uname
        session['staff_role'] = 'Platform Owner Admin'
        session['staff_username'] = f"{partner['display_name']} (K&E HQ)"
        session['business_mode'] = normalize_business_mode(row[1], 'hybrid')
        return redirect(f"/portal/{uname}")

    @bp.route('/clients/download-db/<username>')
    def partner_download_client_db(username):
        """Downloads a client store SQLite database directly from Partner HQ."""
        ensure_consultancy_tables()
        partner = _current_partner()
        if not partner:
            return redirect('/consultancy/login')

        if not _partner_has_perm(partner, 'clients_manage'):
            return _redir('/consultancy/clients', error='Permission Denied: Client database downloads require Manage Client Stores permission.')

        uname = _clean_text(username, '').lower()
        conn = get_users_db_connection()
        try:
            cur = conn.cursor()
            cur.execute("SELECT database_file FROM users WHERE LOWER(username) = ?", (uname,))
            row = cur.fetchone()
        finally:
            conn.close()

        db_path = row[0] if row else f"data/client_{uname}.db"
        if db_path and os.path.exists(db_path):
            return send_file(db_path, as_attachment=True, download_name=f"{uname}_audit.db")

        return _redir('/consultancy/clients', error=f"Database file for '{uname}' does not exist on disk.")