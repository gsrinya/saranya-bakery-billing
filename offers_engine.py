"""Automatic festival offers, combo pricing, solemn-day blocking, and Star-only checks.

Rules:
- Zero offers ever apply on a solemn day (e.g., Good Friday, Muharram).
- Star-only offers are enforced server-side here — never just hidden in HTML.
- Default is one offer per item (highest saving wins) unless allow_stacking is enabled.
- Below-cost offers emit explicit warnings so the owner never sells at an accidental loss.
- Exact Decimal arithmetic rounded ROUND_HALF_UP to ₹0.01.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal, ROUND_HALF_UP

from festivals import is_solemn_day

PENNY = Decimal("0.01")
ZERO = Decimal("0.00")
HUNDRED = Decimal("100")


def _money(val) -> Decimal:
    return Decimal(str(val)).quantize(PENNY, rounding=ROUND_HALF_UP)


def compute_offer_saving_for_cart(offer: dict, qty_by_pid: dict[int, int], price_by_pid: dict[int, Decimal]) -> tuple[Decimal, list[int]]:
    """Return (total_saving_inr, touched_product_ids) for one offer against the cart."""
    otype = offer["offer_type"]
    val = _money(offer["value"])
    pid_a = offer["product_id"]
    pid_b = offer["combo_product_id"]

    if otype == "percent":
        if pid_a is None:
            subtotal = sum((price_by_pid[p] * q for p, q in qty_by_pid.items()), ZERO)
            saving = _money(subtotal * val / HUNDRED)
            return (saving, list(qty_by_pid.keys())) if saving > ZERO else (ZERO, [])
        qty = qty_by_pid.get(pid_a, 0)
        if qty <= 0:
            return ZERO, []
        line = _money(price_by_pid[pid_a] * qty)
        saving = _money(line * val / HUNDRED)
        return (saving, [pid_a]) if saving > ZERO else (ZERO, [])

    if otype == "flat":
        if pid_a is None:
            subtotal = sum((price_by_pid[p] * q for p, q in qty_by_pid.items()), ZERO)
            if subtotal <= ZERO:
                return ZERO, []
            saving = min(val, subtotal)
            return (saving, list(qty_by_pid.keys())) if saving > ZERO else (ZERO, [])
        qty = qty_by_pid.get(pid_a, 0)
        if qty <= 0:
            return ZERO, []
        line = _money(price_by_pid[pid_a] * qty)
        saving = min(val, line)
        return (saving, [pid_a]) if saving > ZERO else (ZERO, [])

    if otype == "combo":
        if pid_a is None:
            return ZERO, []
        qa_req = max(1, int(offer.get("combo_qty_a") or 1))
        qa_have = qty_by_pid.get(pid_a, 0)
        if pid_b is None or pid_b == pid_a:
            bundles = qa_have // qa_req
            if bundles <= 0:
                return ZERO, []
            max_line = _money(price_by_pid[pid_a] * (bundles * qa_req))
            saving = min(_money(val * bundles), max_line)
            return (saving, [pid_a]) if saving > ZERO else (ZERO, [])
        qb_req = max(1, int(offer.get("combo_qty_b") or 1))
        qb_have = qty_by_pid.get(pid_b, 0)
        bundles = min(qa_have // qa_req, qb_have // qb_req)
        if bundles <= 0:
            return ZERO, []
        max_line = _money(
            price_by_pid[pid_a] * (bundles * qa_req)
            + price_by_pid[pid_b] * (bundles * qb_req)
        )
        saving = min(_money(val * bundles), max_line)
        return (saving, [pid_a, pid_b]) if saving > ZERO else (ZERO, [])

    return ZERO, []


def check_offer_below_cost(con, offer: dict) -> str | None:
    """Return a clear warning string if an offer can sell below cost, else None."""
    otype = offer["offer_type"]
    val = _money(offer["value"])
    pid_a = offer.get("product_id")
    pid_b = offer.get("combo_product_id")

    if otype in ("percent", "flat") and pid_a is not None:
        p = con.execute("SELECT name, cost, price FROM products WHERE id=?", (pid_a,)).fetchone()
        if not p:
            return None
        cost, price = _money(p["cost"]), _money(p["price"])
        if otype == "percent":
            eff = _money(price * (HUNDRED - val) / HUNDRED)
        else:
            eff = _money(max(ZERO, price - val))
        if eff < cost:
            return (
                f"Offer '{offer['name']}' lowers {p['name']} to ₹{eff:.2f}, "
                f"which is below its cost of ₹{cost:.2f}."
            )

    if otype == "combo" and pid_a is not None:
        pa = con.execute("SELECT name, cost, price FROM products WHERE id=?", (pid_a,)).fetchone()
        if not pa:
            return None
        qa = max(1, int(offer.get("combo_qty_a") or 1))
        bundle_price = _money(pa["price"]) * qa
        bundle_cost = _money(pa["cost"]) * qa
        label = f"{qa}x {pa['name']}"
        if pid_b is not None and pid_b != pid_a:
            pb = con.execute("SELECT name, cost, price FROM products WHERE id=?", (pid_b,)).fetchone()
            if pb:
                qb = max(1, int(offer.get("combo_qty_b") or 1))
                bundle_price += _money(pb["price"]) * qb
                bundle_cost += _money(pb["cost"]) * qb
                label += f" + {qb}x {pb['name']}"
        eff = _money(max(ZERO, bundle_price - val))
        if eff < bundle_cost:
            return (
                f"Combo '{offer['name']}' ({label}) sells at ₹{eff:.2f}, "
                f"below its total cost of ₹{bundle_cost:.2f}."
            )

    return None


def festival_status_for_offer(con, offer: dict, day_iso: str) -> tuple[bool, str | None]:
    """Return (ended, relevant_festival_end_date) for an offer tied to a festival_key.

    Rules:
    - Offers without a `festival_key` (general, birthday, custom event) return (False, None).
    - Looks up enabled rows in `festival_dates` for `theme_key = offer['festival_key']`.
      If none exist, returns (False, None).
    - Matches the festival occurrence for this offer:
      1. Any enabled occurrence overlapping [offer.start_date, offer.end_date].
         It is ended once that festival occurrence's end_date < day_iso.
      2. Otherwise, if an occurrence ended within 30 days before offer.start_date and
         no upcoming occurrence starts within 45 days after offer.end_date, treat it
         as a leftover offer from that finished festival.
    """
    fkey = (offer.get("festival_key") or "").strip()
    if not fkey:
        return False, None

    rows = con.execute(
        """SELECT start_date, end_date
           FROM festival_dates
           WHERE theme_key = ? AND is_enabled = 1
           ORDER BY start_date ASC""",
        (fkey,),
    ).fetchall()
    if not rows:
        return False, None

    o_start = offer.get("start_date") or day_iso
    o_end = offer.get("end_date") or day_iso

    overlapping = [r for r in rows if r["start_date"] <= o_end and r["end_date"] >= o_start]
    if overlapping:
        fest_end = max(r["end_date"] for r in overlapping)
        return fest_end < day_iso, fest_end

    try:
        d_o_start = date.fromisoformat(o_start)
        d_o_end = date.fromisoformat(o_end)
    except ValueError:
        return False, None

    recent_past = None
    upcoming_soon = False
    for r in rows:
        try:
            d_fs = date.fromisoformat(r["start_date"])
            d_fe = date.fromisoformat(r["end_date"])
        except ValueError:
            continue
        if d_fe < d_o_start and (d_o_start - d_fe).days <= 30:
            recent_past = r["end_date"]
        if d_fs > d_o_end and (d_fs - d_o_end).days <= 45:
            upcoming_soon = True

    if recent_past and not upcoming_soon:
        return recent_past < day_iso, recent_past
    return False, None


def is_offer_festival_ended(con, offer: dict, day_iso: str) -> bool:
    """Return True once the offer's tagged festival has finished."""
    ended, _ = festival_status_for_offer(con, offer, day_iso)
    return ended


def is_offer_product_available(con, offer: dict, day_iso: str) -> bool:
    """Return False if an offer targets a specific product that is missing or outside its dates."""
    pid = offer.get("product_id")
    if pid is None:
        return True
    row = con.execute(
        "SELECT available_from, available_to FROM products WHERE id=?",
        (pid,),
    ).fetchone()
    if row is None:
        return False
    af = row["available_from"]
    at = row["available_to"]
    if af and af > day_iso:
        return False
    if at and at < day_iso:
        return False
    return True


def compute_auto_offers(
    con,
    picked: list[tuple[dict, int]],
    customer_is_star: bool,
    day_iso: str,
    allow_stacking: bool = False,
    customer_birth_day: int | None = None,
    customer_birth_month: int | None = None,
    redeemed_offer_ids_this_year: set[int] | None = None,
) -> dict:
    """Compute automatically applied offers for a cart.

    Returns:
      {
        "applied": [{id, name, offer_type, saving, star_only, is_birthday, touched_pids}, ...],
        "total_saving": Decimal,
        "item_savings": {pid: Decimal},
        "item_offer_names": {pid: [str, ...]},
        "blocked_solemn": bool,
        "solemn_name": str | None,
        "below_cost_warnings": [str, ...],
      }
    """
    solemn = is_solemn_day(con, day_iso)
    if solemn:
        return {
            "applied": [],
            "total_saving": ZERO,
            "item_savings": {},
            "item_offer_names": {},
            "blocked_solemn": True,
            "solemn_name": solemn["name"],
            "below_cost_warnings": [],
        }

    try:
        today_month = int(day_iso[5:7])
        today_day = int(day_iso[8:10])
    except (ValueError, IndexError):
        today_month = today_day = 0

    redeemed_set = redeemed_offer_ids_this_year or set()

    qty_by_pid = {int(p["id"]): int(q) for p, q in picked}
    price_by_pid = {int(p["id"]): _money(p["price"]) for p, _q in picked}
    cost_by_pid = {int(p["id"]): _money(p["cost"]) for p, _q in picked}
    name_by_pid = {int(p["id"]): p["name"] for p, _q in picked}

    offer_rows = con.execute(
        """SELECT * FROM offers
           WHERE is_active = 1 AND start_date <= ? AND end_date >= ?
           ORDER BY id DESC""",
        (day_iso, day_iso),
    ).fetchall()

    candidates = []
    for row in offer_rows:
        offer = dict(row)
        if is_offer_festival_ended(con, offer, day_iso):
            continue
        is_bday = bool(offer.get("is_birthday"))
        # Birthday offers are strictly Star-only, exact birth day & month, and once per year.
        if is_bday:
            if not customer_is_star:
                continue
            if not customer_birth_day or not customer_birth_month:
                continue
            if (int(customer_birth_month), int(customer_birth_day)) != (today_month, today_day):
                continue
            if int(offer["id"]) in redeemed_set:
                continue
        elif offer["star_only"] and not customer_is_star:
            continue
        saving, touched = compute_offer_saving_for_cart(offer, qty_by_pid, price_by_pid)
        if saving > ZERO and touched:
            candidates.append((saving, offer, touched))

    # Pick highest saving first.
    candidates.sort(key=lambda x: (-x[0], -x[1]["id"]))

    applied = []
    claimed_pids: set[int] = set()
    item_savings: dict[int, Decimal] = {pid: ZERO for pid in qty_by_pid}
    item_offer_names: dict[int, list[str]] = {pid: [] for pid in qty_by_pid}
    total_saving = ZERO

    for saving, offer, touched in candidates:
        if not allow_stacking and any(pid in claimed_pids for pid in touched):
            continue

        # Clamp saving to remaining net subtotal of touched items
        remaining_touched = sum(
            max(ZERO, _money(price_by_pid[p] * qty_by_pid[p]) - item_savings[p])
            for p in touched
        )
        effective_saving = min(saving, remaining_touched)
        if effective_saving <= ZERO:
            continue

        # Allocate saving proportionally across touched items using running totals
        base_sum = sum(_money(price_by_pid[p] * qty_by_pid[p]) for p in touched)
        cum_base = ZERO
        cum_alloc = ZERO
        for pid in touched:
            line = _money(price_by_pid[pid] * qty_by_pid[pid])
            cum_base += line
            new_alloc = _money(effective_saving * cum_base / base_sum) if base_sum > ZERO else ZERO
            share = new_alloc - cum_alloc
            cum_alloc = new_alloc
            item_savings[pid] = _money(item_savings[pid] + share)
            item_offer_names[pid].append(offer["name"])

        claimed_pids.update(touched)
        total_saving = _money(total_saving + effective_saving)
        applied.append(
            {
                "id": offer["id"],
                "name": offer["name"],
                "offer_type": offer["offer_type"],
                "saving": float(effective_saving),
                "star_only": bool(offer["star_only"] or offer.get("is_birthday")),
                "is_birthday": bool(offer.get("is_birthday")),
                "touched_pids": touched,
            }
        )

    warnings = []
    for pid, q in qty_by_pid.items():
        if item_savings[pid] > ZERO:
            net_line = _money(price_by_pid[pid] * q) - item_savings[pid]
            cost_line = _money(cost_by_pid[pid] * q)
            if net_line < cost_line:
                warnings.append(
                    f"{name_by_pid[pid]}: net sale after offer (₹{net_line:.2f}) "
                    f"is below cost (₹{cost_line:.2f})."
                )

    return {
        "applied": applied,
        "total_saving": total_saving,
        "item_savings": item_savings,
        "item_offer_names": item_offer_names,
        "blocked_solemn": False,
        "solemn_name": None,
        "below_cost_warnings": warnings,
    }
