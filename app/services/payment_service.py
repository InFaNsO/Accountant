from ..database import get_db


# ── Helpers ───────────────────────────────────────────────────────────────────

def _client_unallocated_total(db, client_id):
    """Total payment money for the client that isn't tied to any invoice."""
    row = db.execute(
        """SELECT COALESCE(SUM(p.amount),0) - COALESCE(SUM(pa.amount),0) AS unallocated
           FROM payments p
           LEFT JOIN (
               SELECT payment_id, SUM(amount) AS amount
               FROM payment_allocations
               GROUP BY payment_id
           ) pa ON pa.payment_id = p.id
           WHERE p.client_id = ?""",
        (client_id,),
    ).fetchone()
    return float(row["unallocated"] or 0)


def _get_opening_balance_remaining(db, client_id):
    """How much of the client's opening balance debt is still unpaid.
    OB is covered by the unallocated portion of payments, capped at the OB amount."""
    client = db.execute(
        "SELECT opening_balance FROM clients WHERE id = ?", (client_id,)
    ).fetchone()
    if not client:
        return 0.0
    opening_debt = abs(client["opening_balance"] or 0)
    if opening_debt == 0:
        return 0.0
    unallocated = _client_unallocated_total(db, client_id)
    return max(0.0, opening_debt - unallocated)


def _oldest_unpaid_invoices(db, client_id):
    """Return non-cancelled invoices with a remaining balance, oldest first."""
    return db.execute(
        """SELECT id, total, amount_paid, (total - amount_paid) AS remaining
           FROM invoices
           WHERE client_id = ? AND status NOT IN ('paid','cancelled')
             AND (total - amount_paid) > 0
           ORDER BY issue_date ASC, id ASC""",
        (client_id,),
    ).fetchall()


def _refresh_invoice_paid(db, invoice_id):
    """Recompute amount_paid + status for an invoice from payment_allocations."""
    row = db.execute(
        "SELECT COALESCE(SUM(amount),0) AS paid FROM payment_allocations WHERE invoice_id=?",
        (invoice_id,),
    ).fetchone()
    paid = float(row["paid"] or 0)
    inv = db.execute("SELECT total, status FROM invoices WHERE id=?", (invoice_id,)).fetchone()
    if not inv:
        return
    if inv["status"] == "draft":
        # A draft can take payments (money received before it goes out), but only
        # issuing it moves it out of draft: that is what gives it its serial and
        # takes its stock (invoice_service.update_invoice_status).
        status = "draft"
    elif paid <= 0:
        status = "issued"
    elif paid >= float(inv["total"]):
        status = "paid"
    else:
        status = "partial"
    db.execute(
        "UPDATE invoices SET amount_paid=?, status=? WHERE id=?",
        (paid, status, invoice_id),
    )


def _credit_sources(db, client_id):
    """[(payment_id, free_amount)], oldest first: the money in the client's ordinary
    payments that is not on any invoice and not needed for the opening balance.
    Payments flagged as opening-balance never go to invoices; whatever OB debt they
    leave uncovered is taken from the oldest free money first, as
    recalculate_client_balance does."""
    client = db.execute("SELECT opening_balance FROM clients WHERE id=?", (client_id,)).fetchone()
    if not client:
        return []
    pmts = db.execute(
        """SELECT p.id, p.amount, COALESCE(p.is_opening_balance, 0) AS is_ob,
                  COALESCE((SELECT SUM(amount) FROM payment_allocations
                            WHERE payment_id = p.id), 0) AS allocated
           FROM payments p WHERE p.client_id = ?
           ORDER BY p.payment_date ASC, p.id ASC""",
        (client_id,),
    ).fetchall()
    flagged = sum(float(p["amount"]) for p in pmts if p["is_ob"])
    reserve = max(0.0, max(0.0, float(client["opening_balance"] or 0)) - flagged)
    out = []
    for p in pmts:
        if p["is_ob"]:
            continue
        free = float(p["amount"]) - float(p["allocated"])
        take = min(max(free, 0.0), reserve)
        reserve -= take
        free -= take
        if free > 0.001:
            out.append((p["id"], free))
    return out


def client_credit(db, client_id):
    """Money the client has paid that is waiting for an invoice (what
    apply_client_credit would put on one)."""
    return sum(free for _pid, free in _credit_sources(db, client_id))


def apply_client_credit(db, client_id, invoice_id):
    """Put the client's waiting credit on this invoice, oldest payment first, as far
    as the invoice's unpaid balance goes. Run when an invoice goes out, so an advance
    paid before it existed is counted. Does not commit."""
    inv = db.execute("SELECT total, amount_paid FROM invoices WHERE id=?", (invoice_id,)).fetchone()
    if not inv:
        return
    gap = float(inv["total"]) - float(inv["amount_paid"] or 0)
    applied = 0.0
    for payment_id, free in _credit_sources(db, client_id):
        if gap - applied < 0.01:
            break
        take = min(free, gap - applied)
        db.execute(
            "INSERT INTO payment_allocations (payment_id, invoice_id, amount) VALUES (?,?,?)",
            (payment_id, invoice_id, take),
        )
        applied += take
    if applied > 0.001:
        _refresh_invoice_paid(db, invoice_id)


# ── Public API ────────────────────────────────────────────────────────────────

def recalculate_client_balance(client_id):
    """Re-run payment allocation from scratch for a client.

    1. Clear payment_allocations for this client.
    2. Reset every non-cancelled invoice's amount_paid to 0 / status to 'issued'.
    3. Walk payments oldest-first; skip the OB-coverage portion; allocate the rest to
       the oldest unpaid invoices, and set those invoices' amount_paid from them.
    4. Apply credit opening balance (ob < 0) directly to oldest invoices' amount_paid.
       This comes last: step 3's refresh counts allocation rows only, so run after
       it, it wiped the credit from any invoice that also had a payment on it.
    """
    db = get_db()

    client = db.execute("SELECT opening_balance FROM clients WHERE id=?", (client_id,)).fetchone()
    if not client:
        return

    ob = float(client["opening_balance"] or 0)
    ob_coverage = max(0.0, ob)
    ob_credit   = abs(min(0.0, ob))

    # 1 — clear allocations belonging to this client's payments
    db.execute(
        "DELETE FROM payment_allocations "
        "WHERE payment_id IN (SELECT id FROM payments WHERE client_id=?)",
        (client_id,),
    )
    # 2 — reset invoice paid amounts
    db.execute(
        """UPDATE invoices
              SET amount_paid = 0,
                  status = CASE WHEN status = 'draft' THEN 'draft' ELSE 'issued' END
            WHERE client_id = ? AND status != 'cancelled'""",
        (client_id,),
    )

    # 3 — allocate payment surplus (beyond OB) to invoices
    payments = db.execute(
        "SELECT id, amount, payment_date, is_opening_balance FROM payments "
        "WHERE client_id=? ORDER BY payment_date ASC, id ASC",
        (client_id,),
    ).fetchall()

    # Payments explicitly assigned to the opening balance are never allocated to
    # invoices and are skipped below. They DO count toward covering the OB, so the
    # amount that still needs reserving from ordinary payments is reduced by their sum.
    flagged_sum = sum(
        float(p["amount"]) for p in payments if (p["is_opening_balance"] or 0)
    )

    open_invoices = db.execute(
        "SELECT id, total FROM invoices "
        "WHERE client_id=? AND status NOT IN ('cancelled') "
        "ORDER BY issue_date ASC, id ASC",
        (client_id,),
    ).fetchall()
    inv_gaps  = {inv["id"]: float(inv["total"]) for inv in open_invoices}
    inv_order = [inv["id"] for inv in open_invoices]
    affected  = set()

    ob_budget = max(0.0, ob_coverage - flagged_sum)
    for pmt in payments:
        if pmt["is_opening_balance"] or 0:
            continue  # assigned to opening balance — never allocate to invoices
        pmt_amount = float(pmt["amount"])
        ob_take    = min(pmt_amount, ob_budget)
        ob_budget -= ob_take
        release    = pmt_amount - ob_take
        if release < 0.001:
            continue
        remaining = release
        for inv_id in inv_order:
            if remaining < 0.001:
                break
            gap = inv_gaps.get(inv_id, 0)
            if gap < 0.001:
                continue
            alloc = min(remaining, gap)
            inv_gaps[inv_id] = gap - alloc
            remaining -= alloc
            db.execute(
                "INSERT INTO payment_allocations (payment_id, invoice_id, amount) VALUES (?,?,?)",
                (pmt["id"], inv_id, alloc),
            )
            affected.add(inv_id)

    for inv_id in affected:
        _refresh_invoice_paid(db, inv_id)

    # 4 — apply credit OB directly to oldest invoices (no payment record needed)
    if ob_credit > 0.001:
        remaining = ob_credit
        for inv_id in inv_order:
            if remaining < 0.001:
                break
            gap = inv_gaps.get(inv_id, 0)
            if gap < 0.001:
                continue
            alloc = min(gap, remaining)
            inv_gaps[inv_id] = gap - alloc
            remaining -= alloc
            inv_row = db.execute(
                "SELECT total, amount_paid, status FROM invoices WHERE id=?", (inv_id,)
            ).fetchone()
            new_paid = float(inv_row["amount_paid"]) + alloc
            if inv_row["status"] == "draft":
                new_status = "draft"
            else:
                new_status = "paid" if new_paid >= float(inv_row["total"]) else "partial"
            db.execute(
                "UPDATE invoices SET amount_paid=?, status=? WHERE id=?",
                (new_paid, new_status, inv_id),
            )

    db.commit()


def _reconcile_client_detailed(db, client_id):
    """Reconcile ONE client and return a dict describing exactly what changed
    (newly/no-longer paid invoices + per payment→invoice allocation deltas),
    or None if nothing changed. Idempotent.
    """
    name_row = db.execute("SELECT name FROM clients WHERE id=?", (client_id,)).fetchone()
    if not name_row:
        return None
    inv_num = {
        r["id"]: r["invoice_number"]
        for r in db.execute(
            "SELECT id, invoice_number FROM invoices WHERE client_id=?", (client_id,)
        ).fetchall()
    }

    def _snapshot_allocs():
        out = {}
        for r in db.execute(
            """SELECT pa.payment_id, pa.invoice_id, pa.amount
               FROM payment_allocations pa JOIN payments p ON p.id = pa.payment_id
               WHERE p.client_id = ?""",
            (client_id,),
        ).fetchall():
            key = (r["payment_id"], r["invoice_id"])
            out[key] = out.get(key, 0.0) + float(r["amount"] or 0)
        return out

    def _paid_set():
        return {
            r["id"]
            for r in db.execute(
                "SELECT id FROM invoices WHERE client_id=? AND status='paid'", (client_id,)
            ).fetchall()
        }

    before_alloc, before_paid = _snapshot_allocs(), _paid_set()
    recalculate_client_balance(client_id)
    after_alloc, after_paid = _snapshot_allocs(), _paid_set()

    changes = []
    for key in set(before_alloc) | set(after_alloc):
        b = before_alloc.get(key, 0.0)
        a = after_alloc.get(key, 0.0)
        delta = round(a - b, 2)
        if abs(delta) < 0.01:
            continue
        pid, iid = key
        changes.append({
            "payment_id":     pid,
            "invoice_id":     iid,
            "invoice_number": inv_num.get(iid),
            "before":         round(b, 2),
            "after":          round(a, 2),
            "delta":          delta,
            "direction":      "increased" if delta > 0 else "decreased",
        })

    newly_paid     = [inv_num.get(i, str(i)) for i in sorted(after_paid - before_paid)]
    no_longer_paid = [inv_num.get(i, str(i)) for i in sorted(before_paid - after_paid)]

    if not changes and not newly_paid and not no_longer_paid:
        return None

    changes.sort(key=lambda c: (c["invoice_number"] or "", c["payment_id"]))
    return {
        "client_id":               client_id,
        "client_name":             name_row["name"],
        "newly_paid_invoices":     newly_paid,
        "no_longer_paid_invoices": no_longer_paid,
        "allocation_changes":      changes,
    }


def reconcile_client_detailed(client_id):
    """Public wrapper: reconcile one client and return the change-detail dict
    (or None if nothing changed)."""
    return _reconcile_client_detailed(get_db(), client_id)


def reconcile_all_clients(detailed=False):
    """Re-run payment allocation for every client.

    Applies each client's unallocated payments to their oldest unpaid invoices
    (this is what fixes invoices left unpaid because a payment was recorded before
    its invoice existed, or never allocated). Idempotent — safe to run repeatedly.

    Returns a summary dict: clients_processed, invoices_newly_paid, total_paid_invoices.
    When detailed=True, also includes affected_clients + an `affected` list, where each
    entry describes the per-client newly/no-longer-paid invoices and allocation deltas.
    """
    db = get_db()
    client_ids = [r["id"] for r in db.execute("SELECT id FROM clients ORDER BY id").fetchall()]
    before_paid = {
        r["id"] for r in db.execute("SELECT id FROM invoices WHERE status='paid'").fetchall()
    }

    affected = []
    for cid in client_ids:
        if detailed:
            d = _reconcile_client_detailed(db, cid)
            if d:
                affected.append(d)
        else:
            recalculate_client_balance(cid)

    after_paid = {
        r["id"] for r in db.execute("SELECT id FROM invoices WHERE status='paid'").fetchall()
    }
    summary = {
        "clients_processed":   len(client_ids),
        "invoices_newly_paid": len(after_paid - before_paid),
        "total_paid_invoices": len(after_paid),
    }
    if detailed:
        summary["affected_clients"] = len(affected)
        summary["affected"] = affected
    return summary


def create_payment(data):
    """Record a payment against a client ledger as a single row.

    Allocations are inserted into payment_allocations:
      - If invoice_id is supplied → one allocation to that invoice.
      - Otherwise → opening-balance coverage stays unallocated; surplus is allocated
        to the oldest unpaid invoices in order; any leftover stays unallocated (credit).
    """
    db = get_db()
    client_id  = int(data["client_id"])
    amount     = float(data["amount"])
    explicit   = data.get("invoice_id")
    company_id = int(data["company_id"]) if data.get("company_id") else None
    _ob        = data.get("is_opening_balance")
    is_ob      = 1 if _ob in (1, True, "1", "true", "True", "on", "yes") else 0

    cur = db.execute(
        """INSERT INTO payments (client_id, invoice_id, company_id, amount, payment_date, method, reference, notes, is_opening_balance)
           VALUES (?, NULL, ?, ?, ?, ?, ?, ?, ?)""",
        (client_id, company_id, amount, data["payment_date"],
         data.get("method", "cash"), data.get("reference"), data.get("notes"), is_ob),
    )
    payment_id = cur.lastrowid

    # Opening-balance payments are assigned to the old balance — never allocated to invoices.
    if is_ob:
        db.commit()
        return payment_id

    affected = set()

    if explicit:
        db.execute(
            "INSERT INTO payment_allocations (payment_id, invoice_id, amount) VALUES (?,?,?)",
            (payment_id, int(explicit), amount),
        )
        affected.add(int(explicit))
    else:
        remaining = amount

        # Skip the portion that goes toward opening balance — leave it unallocated.
        ob_remaining = _get_opening_balance_remaining(db, client_id)
        # _get_opening_balance_remaining already accounts for the row we just inserted
        # (which is fully unallocated). Subtract the share that came from THIS payment.
        # Simpler: recompute ignoring this payment.
        prior_unallocated = _client_unallocated_total(db, client_id) - amount
        client = db.execute("SELECT opening_balance FROM clients WHERE id=?", (client_id,)).fetchone()
        opening_debt = abs(float(client["opening_balance"] or 0)) if client else 0.0
        ob_already_covered = min(prior_unallocated, opening_debt)
        ob_gap = max(0.0, opening_debt - ob_already_covered)
        ob_take = min(remaining, ob_gap)
        remaining -= ob_take

        if remaining > 0.001:
            for inv in _oldest_unpaid_invoices(db, client_id):
                if remaining < 0.001:
                    break
                apply = min(float(inv["remaining"]), remaining)
                db.execute(
                    "INSERT INTO payment_allocations (payment_id, invoice_id, amount) VALUES (?,?,?)",
                    (payment_id, inv["id"], apply),
                )
                affected.add(inv["id"])
                remaining -= apply
        # Any further leftover stays unallocated on the payment row → credit.

    for inv_id in affected:
        _refresh_invoice_paid(db, inv_id)

    db.commit()
    return payment_id


def set_payment_opening_balance(payment_id, flag):
    """Mark/unmark a payment as 'opening balance' (excluded from invoice allocation
    and reconciliation), then re-reconcile that client so allocations are rebuilt.
    Returns the client_id, or None if the payment doesn't exist.
    """
    db = get_db()
    row = db.execute("SELECT client_id FROM payments WHERE id=?", (payment_id,)).fetchone()
    if not row:
        return None
    db.execute(
        "UPDATE payments SET is_opening_balance=? WHERE id=?",
        (1 if flag else 0, payment_id),
    )
    db.commit()
    recalculate_client_balance(row["client_id"])
    return row["client_id"]


def update_payment(payment_id, data):
    """Update an existing payment's editable fields, then rebuild the client's
    allocations so invoice paid-amounts and balances stay consistent.

    The payment's client is NOT changed here — a payment stays with its client
    (to move it, delete and re-add). company_id must belong to that client, or
    it is cleared. Returns the client_id, or None if the payment is missing.
    """
    db = get_db()
    row = db.execute("SELECT client_id FROM payments WHERE id=?", (payment_id,)).fetchone()
    if not row:
        return None
    client_id = row["client_id"]

    amount = float(data["amount"])
    is_ob  = 1 if data.get("is_opening_balance") in (1, True, "1", "true", "True", "on", "yes") else 0

    # Keep the company only if it belongs to this client.
    company_id = None
    if data.get("company_id"):
        try:
            cid = int(data["company_id"])
        except (TypeError, ValueError):
            cid = None
        if cid is not None and db.execute(
            "SELECT 1 FROM client_companies WHERE id=? AND client_id=?", (cid, client_id)
        ).fetchone():
            company_id = cid

    db.execute(
        """UPDATE payments
              SET amount=?, payment_date=?, method=?, reference=?, notes=?,
                  company_id=?, is_opening_balance=?
            WHERE id=?""",
        (amount, data.get("payment_date"), data.get("method"), data.get("reference"),
         data.get("notes"), company_id, is_ob, payment_id),
    )
    db.commit()
    # Rebuild allocations for the whole client (amount / date / OB-flag changes
    # can shift which invoices this and later payments cover).
    recalculate_client_balance(client_id)
    return client_id


def delete_payment(payment_id):
    db = get_db()
    affected = [r["invoice_id"] for r in db.execute(
        "SELECT invoice_id FROM payment_allocations WHERE payment_id=?", (payment_id,)
    ).fetchall()]
    db.execute("DELETE FROM payment_allocations WHERE payment_id=?", (payment_id,))
    db.execute("DELETE FROM payments WHERE id=?", (payment_id,))
    db.commit()
    for inv_id in affected:
        _refresh_invoice_paid(db, inv_id)
    db.commit()


def get_all_payments():
    return get_db().execute(
        """SELECT p.*, c.name AS client_name, cc.name AS company_name,
                  (SELECT GROUP_CONCAT(i.invoice_number, ', ')
                     FROM payment_allocations pa
                     JOIN invoices i ON i.id = pa.invoice_id
                    WHERE pa.payment_id = p.id) AS invoice_number,
                  (SELECT COALESCE(SUM(amount),0) FROM payment_allocations WHERE payment_id=p.id) AS allocated
           FROM payments p
           JOIN clients c ON p.client_id = c.id
           LEFT JOIN client_companies cc ON p.company_id = cc.id
           ORDER BY p.payment_date DESC, p.created_at DESC"""
    ).fetchall()


def get_payment(payment_id):
    return get_db().execute(
        """SELECT p.*, c.name AS client_name,
                  (SELECT GROUP_CONCAT(i.invoice_number, ', ')
                     FROM payment_allocations pa
                     JOIN invoices i ON i.id = pa.invoice_id
                    WHERE pa.payment_id = p.id) AS invoice_number,
                  (SELECT COALESCE(SUM(amount),0) FROM payment_allocations WHERE payment_id=p.id) AS allocated
           FROM payments p
           JOIN clients c ON p.client_id = c.id
           WHERE p.id=?""",
        (payment_id,),
    ).fetchone()


def get_client_payments(client_id):
    return get_db().execute(
        """SELECT p.*,
                  (SELECT GROUP_CONCAT(i.invoice_number, ', ')
                     FROM payment_allocations pa
                     JOIN invoices i ON i.id = pa.invoice_id
                    WHERE pa.payment_id = p.id) AS invoice_number,
                  (SELECT COALESCE(SUM(amount),0) FROM payment_allocations WHERE payment_id=p.id) AS allocated
           FROM payments p
           WHERE p.client_id = ?
           ORDER BY p.payment_date DESC, p.created_at DESC""",
        (client_id,),
    ).fetchall()


def get_payment_allocations(payment_id):
    """Detail rows showing which invoices a payment was applied against."""
    return get_db().execute(
        """SELECT pa.invoice_id, pa.amount, i.invoice_number, i.issue_date, i.total
           FROM payment_allocations pa
           JOIN invoices i ON i.id = pa.invoice_id
           WHERE pa.payment_id = ?
           ORDER BY i.issue_date, i.id""",
        (payment_id,),
    ).fetchall()


# ── Dashboard stats ────────────────────────────────────────────────────────────

def get_dashboard_stats(date_from=None, date_to=None, client_ids=None):
    """client_ids: None = unrestricted (admin/office view). An iterable (incl.
    empty) scopes every figure to just those clients — used for individual
    sales-rep dashboards so a rep only sees their own clients' numbers."""
    db = get_db()
    windowed = bool(date_from and date_to)
    scoped = client_ids is not None
    ph, cids = ("(NULL)", []) if scoped and not client_ids else \
               ("(" + ",".join("?" * len(client_ids)) + ")", list(client_ids)) if scoped else \
               ("", [])
    client_clause = f" AND client_id IN {ph}" if scoped else ""

    # ── Revenue: payments received in the window (or all-time) ──────────────
    if windowed:
        total_revenue = db.execute(
            f"SELECT COALESCE(SUM(amount),0) AS v FROM payments "
            f"WHERE payment_date BETWEEN ? AND ?{client_clause}",
            (date_from, date_to, *cids),
        ).fetchone()["v"]
        total_invoiced = db.execute(
            f"SELECT COALESCE(SUM(total),0) AS v FROM invoices "
            f"WHERE issue_date BETWEEN ? AND ? AND status != 'cancelled'{client_clause}",
            (date_from, date_to, *cids),
        ).fetchone()["v"]
        invoice_count = db.execute(
            f"SELECT COUNT(*) AS v FROM invoices "
            f"WHERE issue_date BETWEEN ? AND ? AND status != 'cancelled'{client_clause}",
            (date_from, date_to, *cids),
        ).fetchone()["v"]
        total_tax = db.execute(
            f"SELECT COALESCE(SUM(tax_total),0) AS v FROM invoices "
            f"WHERE issue_date BETWEEN ? AND ? AND status != 'cancelled'{client_clause}",
            (date_from, date_to, *cids),
        ).fetchone()["v"]
        payment_count = db.execute(
            f"SELECT COUNT(*) AS v FROM payments WHERE payment_date BETWEEN ? AND ?{client_clause}",
            (date_from, date_to, *cids),
        ).fetchone()["v"]
        unique_payers = db.execute(
            f"SELECT COUNT(DISTINCT client_id) AS v FROM payments "
            f"WHERE payment_date BETWEEN ? AND ?{client_clause}",
            (date_from, date_to, *cids),
        ).fetchone()["v"]
    else:
        total_revenue  = db.execute(
            f"SELECT COALESCE(SUM(amount),0) AS v FROM payments WHERE 1=1{client_clause}",
            cids,
        ).fetchone()["v"]
        total_invoiced = None
        invoice_count  = None
        total_tax      = None
        payment_count  = None
        unique_payers  = None

    # ── Always-current stats ─────────────────────────────────────────────────
    outstanding = db.execute(
        f"SELECT COALESCE(SUM(total - amount_paid),0) AS v "
        f"FROM invoices WHERE status NOT IN ('paid','cancelled'){client_clause}",
        cids,
    ).fetchone()["v"]

    overdue = db.execute(
        f"SELECT COUNT(*) AS v FROM invoices "
        f"WHERE status NOT IN ('paid','cancelled') AND due_date < date('now'){client_clause}",
        cids,
    ).fetchone()["v"]

    total_clients = (len(client_ids) if scoped else
                      db.execute("SELECT COUNT(*) AS v FROM clients").fetchone()["v"])

    # ── Daily sales and revenue for chart ───────────────────────────────────
    if windowed:
        daily_sales = db.execute(
            f"SELECT issue_date AS day, SUM(total) AS total "
            f"FROM invoices WHERE issue_date BETWEEN ? AND ? AND status != 'cancelled'{client_clause} "
            f"GROUP BY day ORDER BY day",
            (date_from, date_to, *cids),
        ).fetchall()
        daily_revenue = db.execute(
            f"SELECT payment_date AS day, SUM(amount) AS total "
            f"FROM payments WHERE payment_date BETWEEN ? AND ?{client_clause} "
            f"GROUP BY day ORDER BY day",
            (date_from, date_to, *cids),
        ).fetchall()
    else:
        daily_sales = db.execute(
            f"SELECT issue_date AS day, SUM(total) AS total "
            f"FROM invoices WHERE status != 'cancelled'{client_clause} "
            f"GROUP BY day ORDER BY day",
            cids,
        ).fetchall()
        daily_revenue = db.execute(
            f"SELECT payment_date AS day, SUM(amount) AS total "
            f"FROM payments WHERE 1=1{client_clause} "
            f"GROUP BY day ORDER BY day",
            cids,
        ).fetchall()

    # ── Recent / windowed invoices ───────────────────────────────────────────
    i_client_clause = f" AND i.client_id IN {ph}" if scoped else ""
    if windowed:
        recent_invoices = db.execute(
            f"SELECT i.*, c.name AS client_name FROM invoices i "
            f"JOIN clients c ON i.client_id = c.id "
            f"WHERE i.issue_date BETWEEN ? AND ?{i_client_clause} "
            f"ORDER BY i.issue_date DESC, i.id DESC LIMIT 10",
            (date_from, date_to, *cids),
        ).fetchall()
    else:
        recent_invoices = db.execute(
            f"SELECT i.*, c.name AS client_name FROM invoices i "
            f"JOIN clients c ON i.client_id = c.id "
            f"WHERE 1=1{i_client_clause} "
            f"ORDER BY i.created_at DESC LIMIT 5",
            cids,
        ).fetchall()

    # Merge daily sales and revenue by day
    sales_dict = {dict(r)['day']: dict(r)['total'] for r in daily_sales}
    revenue_dict = {dict(r)['day']: dict(r)['total'] for r in daily_revenue}
    all_days = sorted(set(sales_dict.keys()) | set(revenue_dict.keys()))
    monthly_merged = [
        {
            'month': d,
            'sales': sales_dict.get(d, 0),
            'revenue': revenue_dict.get(d, 0)
        }
        for d in all_days
    ]

    return {
        "total_revenue":   total_revenue,
        "total_invoiced":  total_invoiced,
        "invoice_count":   invoice_count,
        "total_tax":       total_tax,
        "payment_count":   payment_count,
        "unique_payers":   unique_payers,
        "outstanding":     outstanding,
        "overdue_count":   overdue,
        "total_clients":   total_clients,
        "monthly_revenue": monthly_merged,
        "recent_invoices": recent_invoices,
    }
