"""Mock shop backend for Voice Bahi-Khata: customers, stock, credit ledger,
owner approvals, WhatsApp outbox and an audit log of every action.

All money/stock arithmetic and every business rule lives here, never in the
model. The voice agent can only *propose* (prepare_entry) and *commit* a draft
that this module validated.
"""

from __future__ import annotations

import difflib
import json
import sqlite3
import threading
import time
from pathlib import Path

DB_PATH = Path(__file__).with_name("khata.db")
SHOP_NAME = "Sharma Kirana Store"
DUPLICATE_WINDOW_S = 15 * 60
UNDO_WINDOW_S = 24 * 60 * 60
NEW_CUSTOMER_LIMIT = 1000

# id, name, aliases, note, balance, credit_limit, preferred language
SEED_CUSTOMERS = [
    ("C1", "Ramesh Kumar", ["ramesh", "ramesh kumar", "रमेश", "रमेश कुमार", "ramesh master ji"],
     "School teacher, Gandhi Nagar", 1200, 3000, "hi"),
    ("C2", "Ramesh Yadav", ["ramesh", "ramesh yadav", "रमेश", "रमेश यादव", "doodh wale ramesh"],
     "Doodh wale, Station Road", 2650, 3000, "hi"),
    ("C3", "Sunita Devi", ["sunita", "sunita devi", "सुनीता", "सुनीता देवी"],
     "Gali no. 4", 400, 2000, "hi"),
    ("C4", "Murugan", ["murugan", "முருகன்", "murugan anna", "मुरुगन"],
     "Auto driver, Tamil colony", 800, 2500, "ta"),
    ("C5", "Lakshmi Iyer", ["lakshmi", "lakshmi iyer", "லட்சுமி", "लक्ष्मी"],
     "Temple street", 0, 1500, "ta"),
    ("C6", "Abdul Rahim", ["abdul", "abdul rahim", "rahim", "अब्दुल", "रहीम"],
     "Tailor shop, Main bazaar", 950, 2000, "hi"),
]

# id, name, unit, price per unit, stock, reorder level, aliases (Hindi/Tamil/English)
SEED_ITEMS = [
    ("I1", "Rice (Sona Masoori)", "kg", 60, 50, 10,
     ["rice", "chawal", "chaawal", "चावल", "arisi", "அரிசி", "sona masoori"]),
    ("I2", "Sugar", "kg", 45, 30, 8,
     ["sugar", "cheeni", "chini", "shakkar", "चीनी", "शक्कर", "sakkarai", "சர்க்கரை"]),
    ("I3", "Wheat Atta (5kg pack)", "pack", 240, 12, 4,
     ["atta", "aata", "आटा", "gehun atta", "wheat flour", "godhumai maavu", "கோதுமை மாவு"]),
    ("I4", "Toor Dal", "kg", 140, 20, 5,
     ["toor dal", "arhar dal", "tuvar dal", "dal", "daal", "दाल", "अरहर दाल", "thuvaram paruppu", "paruppu", "பருப்பு"]),
    ("I5", "Moong Dal", "kg", 120, 15, 5,
     ["moong dal", "moong", "मूंग दाल", "dal", "daal", "दाल", "pasi paruppu", "paruppu", "பருப்பு"]),
    ("I6", "Mustard Oil (1L)", "litre", 180, 18, 5,
     ["mustard oil", "sarson tel", "sarson ka tel", "सरसों तेल", "tel", "तेल", "oil", "ennai", "எண்ணெய்", "kadugu ennai"]),
    ("I7", "Sunflower Oil (1L)", "litre", 150, 20, 5,
     ["sunflower oil", "refined", "refined tel", "tel", "तेल", "oil", "ennai", "எண்ணெய்", "sooriyakanthi ennai"]),
    ("I8", "Tea Leaves (250g)", "pack", 130, 25, 5,
     ["tea", "chai", "chai patti", "चाय", "चाय पत्ती", "theyilai", "tea powder", "டீ தூள்"]),
    ("I9", "Milk (500ml)", "packet", 30, 6, 10,
     ["milk", "doodh", "दूध", "paal", "பால்"]),
    ("I10", "Salt (1kg)", "pack", 25, 40, 8,
     ["salt", "namak", "नमक", "uppu", "உப்பு"]),
]

SCHEMA = """
CREATE TABLE IF NOT EXISTS customers (id TEXT PRIMARY KEY, name TEXT, aliases TEXT, note TEXT,
  balance REAL, credit_limit REAL, lang TEXT);
CREATE TABLE IF NOT EXISTS items (id TEXT PRIMARY KEY, name TEXT, unit TEXT, price REAL, stock REAL,
  reorder_level REAL, aliases TEXT);
CREATE TABLE IF NOT EXISTS drafts (id TEXT PRIMARY KEY, customer_id TEXT, kind TEXT, lines TEXT,
  amount REAL, balance_before REAL, balance_after REAL, requires_approval INTEGER, warnings TEXT,
  status TEXT, created_at REAL);
CREATE TABLE IF NOT EXISTS entries (id TEXT PRIMARY KEY, draft_id TEXT, customer_id TEXT, kind TEXT,
  lines TEXT, amount REAL, balance_after REAL, status TEXT, created_at REAL, approval_id TEXT,
  undone_at REAL, undo_reason TEXT);
CREATE TABLE IF NOT EXISTS approvals (id TEXT PRIMARY KEY, draft_id TEXT, customer_id TEXT, reason TEXT,
  status TEXT, created_at REAL, decided_at REAL);
CREATE TABLE IF NOT EXISTS escalations (id TEXT PRIMARY KEY, reason TEXT, summary TEXT, status TEXT,
  created_at REAL);
CREATE TABLE IF NOT EXISTS outbox (id INTEGER PRIMARY KEY AUTOINCREMENT, customer_id TEXT, channel TEXT,
  message TEXT, created_at REAL);
CREATE TABLE IF NOT EXISTS actions (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, actor TEXT, name TEXT,
  args TEXT, status TEXT, summary TEXT, ms REAL);
CREATE TABLE IF NOT EXISTS transcripts (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, role TEXT, text TEXT);
"""


def norm(text: str) -> str:
    text = (text or "").lower().strip()
    for ch in ".,!?;:'\"()[]{}":
        text = text.replace(ch, " ")
    return " ".join(text.split())


def money(x: float) -> float | int:
    x = round(float(x), 2)
    return int(x) if x == int(x) else x


class Khata:
    def __init__(self, path: Path = DB_PATH):
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        with self.lock:
            self.conn.executescript(SCHEMA)
            if not self.conn.execute("SELECT 1 FROM customers LIMIT 1").fetchone():
                self._seed()

    # ------------------------------------------------------------------ setup
    def _seed(self) -> None:
        c = self.conn
        for cid, name, aliases, note, bal, lim, lang in SEED_CUSTOMERS:
            c.execute("INSERT INTO customers VALUES (?,?,?,?,?,?,?)",
                      (cid, name, json.dumps(aliases, ensure_ascii=False), note, bal, lim, lang))
        for iid, name, unit, price, stock, reorder, aliases in SEED_ITEMS:
            c.execute("INSERT INTO items VALUES (?,?,?,?,?,?,?)",
                      (iid, name, unit, price, stock, reorder, json.dumps(aliases, ensure_ascii=False)))
        c.commit()

    def reset(self) -> None:
        with self.lock:
            for t in ("customers", "items", "drafts", "entries", "approvals", "escalations", "outbox", "actions",
                      "transcripts"):
                self.conn.execute(f"DELETE FROM {t}")
            self.conn.execute("DELETE FROM sqlite_sequence")
            self._seed()

    def _next_id(self, prefix: str, table: str, start: int = 101) -> str:
        n = self.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        return f"{prefix}{start + n}"

    # ---------------------------------------------------------------- lookups
    def _customer(self, cid: str):
        return self.conn.execute("SELECT * FROM customers WHERE id=?", ((cid or "").strip().upper(),)).fetchone()

    def _items(self):
        return self.conn.execute("SELECT * FROM items ORDER BY CAST(substr(id, 2) AS INTEGER)").fetchall()

    def _resolve_item(self, query: str):
        """Returns (item_row | None, candidate_rows, match_kind)."""
        q = norm(query)
        items = self._items()
        by_id = [r for r in items if r["id"].lower() == q]
        if by_id:
            return by_id[0], by_id, "id"
        exact = [r for r in items if q == norm(r["name"]) or q in [norm(a) for a in json.loads(r["aliases"])]]
        if len(exact) == 1:
            return exact[0], exact, "exact"
        if len(exact) > 1:
            return None, exact, "ambiguous"
        # Fuzzy: transcription spelling variants such as "chaval" or "cheeni ka".
        alias_map: dict[str, list] = {}
        for r in items:
            for a in [r["name"]] + json.loads(r["aliases"]):
                alias_map.setdefault(norm(a), []).append(r)
        close = difflib.get_close_matches(q, list(alias_map), n=4, cutoff=0.72)
        if not close:  # try each word, e.g. "sarson wala tel"
            for word in q.split():
                close += difflib.get_close_matches(word, list(alias_map), n=2, cutoff=0.8)
        cands = {r["id"]: r for a in close for r in alias_map[a]}
        if len(cands) == 1:
            row = next(iter(cands.values()))
            return row, [row], "fuzzy"
        if cands:
            return None, list(cands.values()), "ambiguous"
        return None, [], "unknown"

    # ------------------------------------------------------------------ tools
    def find_customer(self, name: str) -> dict:
        q = norm(name)
        if not q:
            return {"status": "error", "error": "empty_name"}
        qt = set(q.split())
        scored = []
        for r in self.conn.execute("SELECT * FROM customers").fetchall():
            cands = [norm(r["name"])] + [norm(a) for a in json.loads(r["aliases"])]
            if q in cands:
                score = 1.0
            else:
                score = max(difflib.SequenceMatcher(None, q, c).ratio() for c in cands)
                if any(qt & set(c.split()) for c in cands):
                    score = max(score, 0.85)
            if score >= 0.6:
                scored.append((score, r))
        scored.sort(key=lambda s: -s[0])
        matches = [{"customer_id": r["id"], "name": r["name"], "note": r["note"],
                    "balance": money(r["balance"]), "credit_limit": money(r["credit_limit"]),
                    "match_score": round(s, 2)} for s, r in scored[:5]]
        if not matches:
            return {"status": "not_found", "query": name,
                    "hint": "Ask the user to repeat or spell the name. Do not create customers."}
        top = scored[0][0]
        strong = [m for m in matches if m["match_score"] >= 0.95]
        if len(strong) == 1 or (len(matches) == 1 and top >= 0.75):
            return {"status": "unique", "customer": matches[0]}
        return {"status": "multiple_matches", "matches": matches,
                "hint": "Ask which one, using the note (e.g. 'teacher wale ya doodh wale?')."}

    def create_customer(self, name: str, note: str = "", user_confirmed: bool = False, lang: str = "hi") -> dict:
        """Open a new khata. New customers start at zero balance with the default credit limit."""
        with self.lock:
            name = " ".join((name or "").split()).title()
            if len(name) < 2:
                return {"status": "error", "error": "name_required"}
            if not user_confirmed:
                return {"status": "error", "error": "user_confirmation_required",
                        "hint": "Read the name (and note) back and get a yes first."}
            same = [r for r in self.conn.execute("SELECT * FROM customers").fetchall() if norm(r["name"]) == norm(name)]
            if same and not note:
                return {"status": "needs_clarification", "issues": [{"type": "same_name_exists",
                        "existing": [{"customer_id": r["id"], "name": r["name"], "note": r["note"]} for r in same]}],
                        "hint": "Ask for a note (area / work) to tell them apart, or use the existing customer."}
            n = self.conn.execute("SELECT COUNT(*) FROM customers").fetchone()[0]
            cid = f"C{n + 1}"
            aliases = [norm(name)] + [p for p in norm(name).split() if len(p) > 2]
            lang = lang if lang in ("hi", "ta") else "hi"
            self.conn.execute("INSERT INTO customers VALUES (?,?,?,?,?,?,?)",
                              (cid, name, json.dumps(aliases, ensure_ascii=False), note or "New customer", 0,
                               NEW_CUSTOMER_LIMIT, lang))
            self.conn.commit()
            return {"status": "created", "customer_id": cid, "name": name, "note": note,
                    "balance": 0, "credit_limit": NEW_CUSTOMER_LIMIT,
                    "hint": "Tell them the khata is open with limit Rs "
                            f"{NEW_CUSTOMER_LIMIT}, then continue the original request (e.g. the udhaar entry)."}

    def vocabulary(self) -> str:
        """Names the shop uses, so the model hears 'Murugan' or 'sarson tel' instead of guessing."""
        with self.lock:
            cust = "; ".join(f"{r['name']} ({r['note']})" for r in self.conn.execute("SELECT * FROM customers"))
            items = "; ".join(f"{r['name']} [{', '.join(json.loads(r['aliases'])[:6])}]" for r in self._items())
            return f"KNOWN KHATA CUSTOMERS: {cust}\nSHOP ITEMS (spoken names in brackets): {items}"

    def log_transcript(self, role: str, text: str) -> None:
        with self.lock:
            self.conn.execute("INSERT INTO transcripts (ts, role, text) VALUES (?,?,?)", (time.time(), role, text))
            self.conn.commit()

    def list_khatas(self, only_due: bool = True) -> dict:
        with self.lock:
            rows = self.conn.execute("SELECT * FROM customers ORDER BY balance DESC").fetchall()
            khatas = [{"customer_id": r["id"], "name": r["name"], "note": r["note"], "balance_due": money(r["balance"]),
                       "credit_limit": money(r["credit_limit"]), "near_limit": r["balance"] >= 0.85 * r["credit_limit"]}
                      for r in rows if r["balance"] > 0 or not only_due]
            return {"status": "ok", "count": len(khatas), "total_due": money(sum(k["balance_due"] for k in khatas)),
                    "khatas": khatas}

    def draft_created_at(self, draft_id: str) -> float | None:
        with self.lock:
            r = self.conn.execute("SELECT created_at FROM drafts WHERE id=?", (draft_id,)).fetchone()
            return r["created_at"] if r else None

    def _lookup(self, ref: str):
        """A customer_id (C4) or a name as heard. Returns (row, None) or (None, find_customer-style result)."""
        row = self._customer(ref)
        if row:
            return row, None
        found = self.find_customer(ref)
        if found["status"] == "unique":
            return self._customer(found["customer"]["customer_id"]), None
        return None, found

    def get_customer_account(self, customer: str) -> dict:
        r, problem = self._lookup(customer)
        if not r:
            return problem
        rows = self.conn.execute(
            "SELECT * FROM entries WHERE customer_id=? ORDER BY created_at DESC LIMIT 5", (r["id"],)).fetchall()
        return {"status": "ok", "customer_id": r["id"], "name": r["name"], "balance_due": money(r["balance"]),
                "credit_limit": money(r["credit_limit"]),
                "available_credit": money(r["credit_limit"] - r["balance"]),
                "recent_entries": [self._entry_view(e) for e in rows]}

    def check_stock(self, item: str) -> dict:
        row, cands, kind = self._resolve_item(item)
        rows = [row] if row else cands
        if not rows:
            return {"status": "unknown_item", "query": item}
        return {"status": "ok" if row else "ambiguous_item", "match": kind,
                "items": [{"item_id": r["id"], "name": r["name"], "stock": money(r["stock"]), "unit": r["unit"],
                           "price_per_unit": money(r["price"]), "low_stock": r["stock"] <= r["reorder_level"]}
                          for r in rows]}

    def prepare_entry(self, customer_id: str, kind: str, items: list | None = None,
                      amount: float | None = None, merge_with_pending: bool | None = None) -> dict:
        with self.lock:
            cust, problem = self._lookup(customer_id)
            if not cust:
                return problem
            if kind not in ("credit_sale", "payment"):
                return {"status": "error", "error": "kind must be credit_sale or payment"}
            issues, warnings, lines = [], [], []
            now = time.time()

            # One unconfirmed draft per customer. A new request must say whether it adds to that draft or
            # replaces it (a correction), so nothing the person asked for is dropped silently.
            pending = self.conn.execute(
                "SELECT * FROM drafts WHERE customer_id=? AND status='awaiting_confirmation' ORDER BY created_at DESC "
                "LIMIT 1", (cust["id"],)).fetchone()
            if pending and merge_with_pending is None:
                return {"status": "pending_draft_exists", "pending_draft_id": pending["id"],
                        "pending_kind": pending["kind"], "pending_total": money(pending["amount"]),
                        "pending_lines": [f"{l['name']} x{l['quantity']}" for l in json.loads(pending["lines"])],
                        "hint": "Call prepare_entry again with merge_with_pending=true if this ADDS to the pending "
                                "draft (e.g. 'chawal bhi likho'), or false if it CORRECTS/replaces it "
                                "(e.g. 'nahi, 3 kilo'). Decide from the conversation; ask only if truly unclear."}
            if pending and merge_with_pending and pending["kind"] == kind:
                old = json.loads(pending["lines"])
                # The model may send only the additions or restate the whole list: a new line identical to an
                # unmatched pending line (same item, same quantity) is a restatement, not a second portion.
                unmatched = [(l["item_id"], float(l["quantity"])) for l in old if l["item_id"]]
                additions = []
                for raw in items or []:
                    row, _, _ = self._resolve_item(str(raw.get("item", "")).strip())
                    try:
                        key = (row["id"], float(raw.get("quantity"))) if row else None
                    except (TypeError, ValueError):
                        key = None
                    if key in unmatched:
                        unmatched.remove(key)
                    else:
                        additions.append(raw)
                items = [{"item": l["item_id"], "quantity": l["quantity"]} for l in old if l["item_id"]] + additions
                if kind == "credit_sale":
                    extra = sum(l["line_total"] for l in old if not l["item_id"])
                    amount = (float(amount or 0) + extra) or None
                else:
                    amount = float(amount or 0) + pending["amount"]

            if kind == "credit_sale":
                try:
                    amt = float(amount or 0)
                except (TypeError, ValueError):
                    amt = 0
                if amt <= 0 and not items:
                    return {"status": "needs_clarification", "issues": [{"type": "no_items_or_amount"}]}
                if amt > 0:
                    # Plain rupee udhaar ("Murugan ko 300 udhaar"), alone or next to items: no stock movement.
                    lines.append({"item_id": None, "name": "Udhaar (amount only)", "quantity": 1, "unit": "",
                                  "rate": money(amt), "line_total": money(amt)})
                    if amt > 5000:
                        warnings.append({"type": "unusual_amount", "amount": money(amt)})

            if kind == "credit_sale" and items:
                for raw in items:
                    heard = str(raw.get("item", "")).strip()
                    qty = raw.get("quantity")
                    row, cands, match = self._resolve_item(heard)
                    if row is None:
                        if match == "ambiguous":
                            issues.append({"type": "ambiguous_item", "heard": heard,
                                           "options": [{"item_id": c["id"], "name": c["name"],
                                                        "price_per_unit": money(c["price"]), "unit": c["unit"]}
                                                       for c in cands]})
                        else:
                            issues.append({"type": "unknown_item", "heard": heard})
                        continue
                    try:
                        qty = float(qty)
                    except (TypeError, ValueError):
                        qty = 0
                    if qty <= 0:
                        issues.append({"type": "invalid_quantity", "item": row["name"], "heard": raw.get("quantity")})
                        continue
                    if qty > row["stock"]:
                        issues.append({"type": "insufficient_stock", "item": row["name"],
                                       "requested": money(qty), "available": money(row["stock"]), "unit": row["unit"]})
                        continue
                    if (row["unit"] in ("kg", "litre") and qty > 20) or (row["unit"] not in ("kg", "litre") and qty > 10):
                        warnings.append({"type": "unusual_quantity", "item": row["name"], "quantity": money(qty),
                                         "hint": "Explicitly double-check this quantity in the read-back."})
                    if match == "fuzzy":
                        warnings.append({"type": "fuzzy_item_match", "heard": heard, "matched": row["name"]})
                    left = row["stock"] - qty
                    if left <= row["reorder_level"]:
                        warnings.append({"type": "low_stock_after_sale", "item": row["name"],
                                         "stock_after": money(left), "unit": row["unit"]})
                    lines.append({"item_id": row["id"], "name": row["name"], "quantity": money(qty),
                                  "unit": row["unit"], "rate": money(row["price"]),
                                  "line_total": money(qty * row["price"])})
                if issues:
                    return {"status": "needs_clarification", "customer": cust["name"], "issues": issues,
                            "resolved_lines": lines,
                            "hint": "Ask the user only about the issues. Then call prepare_entry again with all items."}
            if kind == "credit_sale":
                total = sum(l["line_total"] for l in lines)
                after = cust["balance"] + total
                sig = sorted((l["item_id"] or "", l["line_total"]) for l in lines)
                for e in self.conn.execute(
                        "SELECT * FROM entries WHERE customer_id=? AND kind='credit_sale' AND status='active' "
                        "AND created_at>?", (cust["id"], now - DUPLICATE_WINDOW_S)).fetchall():
                    if sorted((l["item_id"] or "", l["line_total"]) for l in json.loads(e["lines"])) == sig:
                        warnings.append({"type": "possible_duplicate", "existing_entry_id": e["id"],
                                         "minutes_ago": int((now - e["created_at"]) // 60),
                                         "hint": "Ask whether this is a new purchase or the same one again."})
            else:  # payment
                try:
                    total = float(amount)
                except (TypeError, ValueError):
                    total = 0
                if total <= 0:
                    return {"status": "needs_clarification", "issues": [{"type": "invalid_amount", "heard": amount}]}
                if total > 10000:
                    warnings.append({"type": "unusual_amount", "amount": money(total)})
                if total > cust["balance"]:
                    warnings.append({"type": "payment_exceeds_due", "due": money(cust["balance"]),
                                     "hint": "Confirm the extra will be kept as advance."})
                after = cust["balance"] - total

            requires_approval = kind == "credit_sale" and after > cust["credit_limit"]
            replaced = [{"draft_id": r["id"], "kind": r["kind"], "total": money(r["amount"]),
                         "lines": [l["name"] for l in json.loads(r["lines"])]}
                        for r in self.conn.execute("SELECT * FROM drafts WHERE customer_id=? AND status='awaiting_confirmation'",
                                                   (cust["id"],))]
            self.conn.execute("UPDATE drafts SET status='superseded' WHERE customer_id=? AND status='awaiting_confirmation'",
                              (cust["id"],))
            did = self._next_id("D", "drafts")
            self.conn.execute("INSERT INTO drafts VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                              (did, cust["id"], kind, json.dumps(lines, ensure_ascii=False), total, cust["balance"],
                               after, int(requires_approval), json.dumps(warnings, ensure_ascii=False),
                               "awaiting_confirmation", now))
            self.conn.commit()
            result = {"status": "draft_ready", "draft_id": did, "customer": cust["name"], "kind": kind,
                      "lines": lines, "total": money(total), "balance_before": money(cust["balance"]),
                      "balance_after": money(after), "credit_limit": money(cust["credit_limit"]),
                      "requires_owner_approval": requires_approval, "warnings": warnings}
            if replaced:
                result["replaced_drafts"] = replaced
                result["replaced_hint"] = ("This customer's earlier unconfirmed draft was replaced. If the person still "
                                           "wants it, call prepare_entry again with everything combined (items + amount).")
            if requires_approval:
                result["next_step"] = ("Balance would exceed the credit limit by "
                                       f"Rs {money(after - cust['credit_limit'])}. Read back, get the user's yes, "
                                       "then call request_owner_approval. Do NOT commit before approval.")
            else:
                result["next_step"] = "Read back customer, items, total and new balance; commit only after an explicit yes."
            return result

    def request_owner_approval(self, draft_id: str, reason: str = "") -> dict:
        with self.lock:
            d = self.conn.execute("SELECT * FROM drafts WHERE id=?", (draft_id,)).fetchone()
            if not d:
                return {"status": "error", "error": "unknown_draft_id"}
            if d["status"] != "awaiting_confirmation":
                return {"status": "error", "error": f"draft_is_{d['status']}"}
            if not d["requires_approval"]:
                return {"status": "not_needed", "hint": "This draft is within limits; commit after the user's yes."}
            existing = self.conn.execute("SELECT * FROM approvals WHERE draft_id=? AND status='pending'",
                                         (draft_id,)).fetchone()
            if existing:
                return {"status": "already_pending", "approval_id": existing["id"]}
            aid = self._next_id("A", "approvals")
            self.conn.execute("INSERT INTO approvals VALUES (?,?,?,?,?,?,?)",
                              (aid, draft_id, d["customer_id"], reason or "credit_limit_exceeded", "pending",
                               time.time(), None))
            self.conn.commit()
            return {"status": "approval_requested", "approval_id": aid,
                    "hint": "Tell the user the owner has been asked. Wait for a [SYSTEM EVENT] with the decision."}

    def decide_approval(self, approval_id: str, approve: bool) -> dict:
        with self.lock:
            a = self.conn.execute("SELECT * FROM approvals WHERE id=?", (approval_id,)).fetchone()
            if not a:
                return {"status": "error", "error": "unknown_approval_id"}
            if a["status"] != "pending":
                return {"status": "error", "error": f"already_{a['status']}"}
            status = "approved" if approve else "rejected"
            self.conn.execute("UPDATE approvals SET status=?, decided_at=? WHERE id=?", (status, time.time(), approval_id))
            self.conn.commit()
            d = self.conn.execute("SELECT * FROM drafts WHERE id=?", (a["draft_id"],)).fetchone()
            cust = self._customer(a["customer_id"])
            return {"status": status, "approval_id": approval_id, "draft_id": a["draft_id"],
                    "customer": cust["name"], "amount": money(d["amount"]), "balance_after": money(d["balance_after"])}

    def commit_entry(self, draft_id: str, user_confirmed: bool) -> dict:
        with self.lock:
            if not user_confirmed:
                return {"status": "error", "error": "user_confirmation_required",
                        "hint": "Read the draft back and get an explicit yes first."}
            d = self.conn.execute("SELECT * FROM drafts WHERE id=?", (draft_id,)).fetchone()
            if not d:
                return {"status": "error", "error": "unknown_draft_id"}
            if d["status"] == "committed":
                e = self.conn.execute("SELECT id FROM entries WHERE draft_id=?", (draft_id,)).fetchone()
                return {"status": "already_committed", "entry_id": e["id"] if e else None}
            if d["status"] != "awaiting_confirmation":
                return {"status": "error", "error": f"draft_is_{d['status']}",
                        "hint": "A newer draft replaced this one; use the latest draft_id."}
            approval_id = None
            if d["requires_approval"]:
                a = self.conn.execute("SELECT * FROM approvals WHERE draft_id=? ORDER BY created_at DESC LIMIT 1",
                                      (draft_id,)).fetchone()
                if not a:
                    return {"status": "blocked", "error": "owner_approval_required"}
                if a["status"] == "pending":
                    return {"status": "blocked", "error": "approval_pending", "approval_id": a["id"]}
                if a["status"] == "rejected":
                    return {"status": "blocked", "error": "approval_rejected", "approval_id": a["id"]}
                approval_id = a["id"]
            cust = self._customer(d["customer_id"])
            lines = json.loads(d["lines"])
            for l in lines:  # re-check stock at commit time
                if not l["item_id"]:
                    continue
                it = self.conn.execute("SELECT stock FROM items WHERE id=?", (l["item_id"],)).fetchone()
                if it["stock"] < l["quantity"]:
                    return {"status": "error", "error": "insufficient_stock_at_commit", "item": l["name"]}
            delta = d["amount"] if d["kind"] == "credit_sale" else -d["amount"]
            new_bal = cust["balance"] + delta
            eid = self._next_id("E", "entries", 1001)
            now = time.time()
            self.conn.execute("INSERT INTO entries VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                              (eid, draft_id, cust["id"], d["kind"], d["lines"], d["amount"], new_bal, "active",
                               now, approval_id, None, None))
            self.conn.execute("UPDATE customers SET balance=? WHERE id=?", (new_bal, cust["id"]))
            low = []
            for l in lines:
                if not l["item_id"]:
                    continue
                self.conn.execute("UPDATE items SET stock=stock-? WHERE id=?", (l["quantity"], l["item_id"]))
                it = self.conn.execute("SELECT * FROM items WHERE id=?", (l["item_id"],)).fetchone()
                if it["stock"] <= it["reorder_level"]:
                    low.append({"item": it["name"], "stock": money(it["stock"]), "unit": it["unit"]})
            self.conn.execute("UPDATE drafts SET status='committed' WHERE id=?", (draft_id,))
            msg = self._receipt(cust, d["kind"], lines, d["amount"], new_bal)
            self.conn.execute("INSERT INTO outbox (customer_id, channel, message, created_at) VALUES (?,?,?,?)",
                              (cust["id"], "whatsapp (mock)", msg, now))
            self.conn.commit()
            return {"status": "committed", "entry_id": eid, "customer": cust["name"], "amount": money(d["amount"]),
                    "new_balance": money(new_bal), "whatsapp_receipt_sent": True, "low_stock_alerts": low,
                    "hint": "Confirm briefly with the entry id. Mention low stock only if any."}

    def undo_entry(self, entry_id: str | None = None, reason: str = "") -> dict:
        with self.lock:
            if entry_id:
                e = self.conn.execute("SELECT * FROM entries WHERE id=?", (entry_id.strip().upper(),)).fetchone()
            else:
                e = self.conn.execute("SELECT * FROM entries WHERE status='active' ORDER BY created_at DESC LIMIT 1").fetchone()
            if not e:
                return {"status": "error", "error": "no_matching_entry"}
            if e["status"] != "active":
                return {"status": "error", "error": "already_undone", "entry_id": e["id"]}
            if time.time() - e["created_at"] > UNDO_WINDOW_S:
                return {"status": "blocked", "error": "undo_window_expired", "hint": "Escalate to the owner."}
            cust = self._customer(e["customer_id"])
            delta = -e["amount"] if e["kind"] == "credit_sale" else e["amount"]
            new_bal = cust["balance"] + delta
            self.conn.execute("UPDATE customers SET balance=? WHERE id=?", (new_bal, cust["id"]))
            for l in json.loads(e["lines"]):
                if l["item_id"]:
                    self.conn.execute("UPDATE items SET stock=stock+? WHERE id=?", (l["quantity"], l["item_id"]))
            self.conn.execute("UPDATE entries SET status='undone', undone_at=?, undo_reason=? WHERE id=?",
                              (time.time(), reason, e["id"]))
            msg = (f"Correction from {SHOP_NAME}: entry {e['id']} of Rs {money(e['amount'])} has been cancelled. "
                   f"Updated balance: Rs {money(new_bal)}.")
            self.conn.execute("INSERT INTO outbox (customer_id, channel, message, created_at) VALUES (?,?,?,?)",
                              (cust["id"], "whatsapp (mock)", msg, time.time()))
            self.conn.commit()
            return {"status": "undone", "entry_id": e["id"], "customer": cust["name"], "kind": e["kind"],
                    "amount": money(e["amount"]), "new_balance": money(new_bal)}

    def escalate_to_owner(self, reason: str, summary: str) -> dict:
        with self.lock:
            xid = self._next_id("X", "escalations")
            self.conn.execute("INSERT INTO escalations VALUES (?,?,?,?,?)", (xid, reason, summary, "open", time.time()))
            self.conn.commit()
            return {"status": "escalated", "escalation_id": xid,
                    "hint": "Tell the user the owner will look at it; nothing was written to the ledger."}

    def resolve_escalation(self, xid: str) -> dict:
        with self.lock:
            cur = self.conn.execute("UPDATE escalations SET status='resolved' WHERE id=? AND status='open'", (xid,))
            self.conn.commit()
            return {"status": "resolved" if cur.rowcount else "error", "escalation_id": xid}

    # ---------------------------------------------------------- presentation
    def _receipt(self, cust, kind, lines, amount, bal) -> str:
        items = ", ".join(f"{l['name']} {l['quantity']} {l['unit']}" for l in lines)
        if cust["lang"] == "ta":
            if kind == "credit_sale":
                return (f"வணக்கம் {cust['name']}, {SHOP_NAME}: {items} — ₹{money(amount)} கடன் கணக்கில் சேர்க்கப்பட்டது. "
                        f"மொத்த நிலுவை: ₹{money(bal)}.")
            return f"வணக்கம் {cust['name']}, ₹{money(amount)} வரவு வைக்கப்பட்டது. நிலுவை: ₹{money(bal)}. நன்றி!"
        if kind == "credit_sale":
            return (f"Namaste {cust['name']} ji, {SHOP_NAME}: {items} — ₹{money(amount)} udhaar khate mein joda gaya. "
                    f"Kul baaki: ₹{money(bal)}.")
        return f"Namaste {cust['name']} ji, ₹{money(amount)} jama ho gaye. Baaki: ₹{money(bal)}. Dhanyavaad!"

    def _entry_view(self, e) -> dict:
        lines = json.loads(e["lines"])
        return {"entry_id": e["id"], "kind": e["kind"], "amount": money(e["amount"]), "status": e["status"],
                "items": ", ".join(f"{l['name']} x{l['quantity']}" for l in lines) or "-",
                "at": time.strftime("%H:%M", time.localtime(e["created_at"]))}

    def log_action(self, actor: str, name: str, args: dict, status: str, summary: str, ms: float | None) -> None:
        with self.lock:
            self.conn.execute("INSERT INTO actions (ts, actor, name, args, status, summary, ms) VALUES (?,?,?,?,?,?,?)",
                              (time.time(), actor, name, json.dumps(args, ensure_ascii=False), status, summary, ms))
            self.conn.commit()

    def state(self) -> dict:
        with self.lock:
            c = self.conn
            names = {r["id"]: r["name"] for r in c.execute("SELECT id, name FROM customers")}
            entries = []
            for e in c.execute("SELECT * FROM entries ORDER BY created_at DESC LIMIT 15"):
                v = self._entry_view(e)
                v.update(customer=names.get(e["customer_id"]), approval_id=e["approval_id"])
                entries.append(v)
            approvals = []
            for a in c.execute("SELECT a.*, d.amount, d.balance_after FROM approvals a JOIN drafts d ON d.id=a.draft_id "
                               "ORDER BY a.created_at DESC LIMIT 8"):
                cust = self._customer(a["customer_id"])
                approvals.append({"approval_id": a["id"], "draft_id": a["draft_id"], "customer": cust["name"],
                                  "amount": money(a["amount"]), "balance_after": money(a["balance_after"]),
                                  "credit_limit": money(cust["credit_limit"]), "reason": a["reason"],
                                  "status": a["status"]})
            return {
                "shop": SHOP_NAME,
                "customers": [{"id": r["id"], "name": r["name"], "note": r["note"], "balance": money(r["balance"]),
                               "credit_limit": money(r["credit_limit"])}
                              for r in c.execute("SELECT * FROM customers ORDER BY id")],
                "items": [{"id": r["id"], "name": r["name"], "unit": r["unit"], "price": money(r["price"]),
                           "stock": money(r["stock"]), "low": r["stock"] <= r["reorder_level"]} for r in self._items()],
                "entries": entries,
                "approvals": approvals,
                "escalations": [dict(r) for r in c.execute("SELECT * FROM escalations ORDER BY created_at DESC LIMIT 8")],
                "outbox": [{"customer": names.get(r["customer_id"]), "message": r["message"],
                            "at": time.strftime("%H:%M:%S", time.localtime(r["created_at"]))}
                           for r in c.execute("SELECT * FROM outbox ORDER BY id DESC LIMIT 10")],
                "actions": [{"at": time.strftime("%H:%M:%S", time.localtime(r["ts"])), "actor": r["actor"],
                             "name": r["name"], "args": json.loads(r["args"] or "{}"), "status": r["status"],
                             "summary": r["summary"], "ms": r["ms"]}
                            for r in c.execute("SELECT * FROM actions ORDER BY id DESC LIMIT 60")],
                "metrics": {
                    "entries_committed": c.execute("SELECT COUNT(*) FROM entries").fetchone()[0],
                    "entries_undone": c.execute("SELECT COUNT(*) FROM entries WHERE status='undone'").fetchone()[0],
                    "approvals_requested": c.execute("SELECT COUNT(*) FROM approvals").fetchone()[0],
                    "escalations": c.execute("SELECT COUNT(*) FROM escalations").fetchone()[0],
                    "clarifications": c.execute(
                        "SELECT COUNT(*) FROM actions WHERE status IN ('needs_clarification','multiple_matches','ambiguous_item')"
                    ).fetchone()[0],
                },
            }
