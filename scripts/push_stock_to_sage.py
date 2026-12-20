#!/usr/bin/env python3
"""
Pushes pending Stock Take counts from the shared Google Sheet (Apps Script Web App)
into Sage Business Cloud Accounting API v3.1 (Ireland) as Stock Movements, logs
every item to the Sheet's Push Log tab, clears Active Counts, and rebuilds
index.html so the live catalogue immediately shows updated Sage stock.

Same-day sales handling:
  For each counted item, fetches Sage /stock_movements created AFTER `countedAt`.
  Let `net_movements_since_count` be the sum of those movements (sales are negative,
  goods received are positive). Then:
      target_qty_now = max(0, counted_qty + net_movements_since_count)
      adjustment     = target_qty_now - live_sage_qty
  If adjustment != 0, posts POST /stock_movements with quantity=adjustment.
  If adjustment == 0, no movement is needed; item is still logged as "Matched Sage"
  and cleared from Active Counts.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from build import compute_fingerprint, normalize_number, render_catalog  # noqa: E402
from sync_sage import (  # noqa: E402
    API_BASE,
    SageClient,
    _http_json,
    extract_category,
    extract_sales_price,
    verify_github_secret_access,
)


def parse_iso_utc(value: str) -> datetime | None:
    if not value:
        return None
    s = value.strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def fetch_active_counts(sync_url: str, sync_token: str) -> dict[str, dict]:
    sep = "&" if "?" in sync_url else "?"
    url = f"{sync_url}{sep}token={urllib.parse.quote(sync_token)}"
    data, _ = _http_json(url, method="GET", timeout=30)
    if not data or not data.get("ok"):
        raise RuntimeError(f"Failed to read Active Counts from Sheet: {data}")
    counts = data.get("counts") or {}
    if not isinstance(counts, dict):
        raise RuntimeError("Unexpected counts payload from Sheet.")
    return counts


def post_complete_push(
    sync_url: str,
    sync_token: str,
    batch_id: str,
    pushed_at: str,
    results: list[dict],
    *,
    clear_all: bool = False,
) -> dict:
    payload = json.dumps(
        {
            "action": "complete_push",
            "token": sync_token,
            "batchId": batch_id,
            "pushedAt": pushed_at,
            "results": results,
            "clearAll": clear_all,
        }
    ).encode("utf-8")
    data, _ = _http_json(
        sync_url,
        method="POST",
        headers={"Content-Type": "text/plain;charset=utf-8"},
        data=payload,
        timeout=120,
        max_retries=1,
    )
    if not data or not data.get("ok"):
        raise RuntimeError(f"Failed to log push results to Sheet: {data}")
    return data


def fetch_stock_items_with_cost(client: SageClient, business_id: str) -> list[dict]:
    """Fetch all Sage stock items including id and cost_price fields."""
    query_variants = [
        "attributes=item_code,description,sales_prices,quantity_in_stock,cost_price,last_cost_price,average_cost_price,barcode,active&items_per_page=100",
        "attributes=item_code,description,sales_prices,quantity_in_stock,barcode,active&items_per_page=100",
        "attributes=all&items_per_page=50",
    ]
    last_err: Exception | None = None
    for idx, query in enumerate(query_variants):
        try:
            return client._fetch_stock_items_with_query(query, business_id)
        except RuntimeError as exc:
            last_err = exc
            if idx < len(query_variants) - 1:
                print(f"Stock items query {idx + 1} failed ({exc}); trying fallback...", file=sys.stderr)
                continue
            raise
    assert last_err is not None
    raise last_err


def fetch_movements_since(
    client: SageClient,
    business_id: str,
    stock_item_id: str,
    counted_dt: datetime | None,
) -> float:
    """Return net stock movement quantity in Sage created strictly AFTER counted_dt."""
    if counted_dt is None:
        return 0.0

    from_date = counted_dt.strftime("%Y-%m-%d")
    base_qs = (
        f"stock_item_id={urllib.parse.quote(stock_item_id)}"
        f"&from_date={urllib.parse.quote(from_date)}"
        "&attributes=created_at,date,quantity,reference,details&items_per_page=100"
    )
    next_url: str | None = f"{API_BASE}/stock_movements?{base_qs}"
    net_qty = 0.0

    try:
        while next_url:
            client._ensure_token()
            headers = {"Authorization": f"Bearer {client.access_token}"}
            if business_id:
                headers["X-Business"] = business_id
            data, _ = _http_json(next_url, headers=headers, timeout=30)
            for mv in data.get("$items") or []:
                ref = str(mv.get("reference") or "")
                det = str(mv.get("details") or "")
                if ref.startswith("EPT-ST-") or det.startswith("EPT-ST-"):
                    continue
                created_dt = parse_iso_utc(str(mv.get("created_at") or ""))
                if created_dt is None:
                    continue
                if created_dt > counted_dt:
                    qty = float(normalize_number(mv.get("quantity")))
                    net_qty += qty

            nxt = data.get("$next")
            if not nxt:
                next_url = None
            elif nxt.startswith("http://") or nxt.startswith("https://"):
                next_url = nxt
            elif nxt.startswith("/v3.1/"):
                next_url = f"https://api.accounting.sage.com{nxt}"
            else:
                next_url = f"{API_BASE}{nxt if nxt.startswith('/') else '/' + nxt}"
    except Exception as exc:  # noqa: BLE001
        print(f"Warning: could not check same-day movements for {stock_item_id} ({exc}); assuming 0.", file=sys.stderr)
        return 0.0

    return round(net_qty, 4)


def post_stock_movement(
    client: SageClient,
    business_id: str,
    *,
    stock_item_id: str,
    date_str: str,
    quantity: float,
    cost_price: float | None,
    reference: str,
    details: str,
) -> str:
    client._ensure_token()
    headers = {
        "Authorization": f"Bearer {client.access_token}",
        "Content-Type": "application/json",
    }
    if business_id:
        headers["X-Business"] = business_id

    full_details = f"{reference} {details}".strip()
    mv_body: dict[str, object] = {
        "stock_item_id": stock_item_id,
        "date": date_str,
        "quantity": quantity,
        "cost_price": round(cost_price, 4) if cost_price is not None and cost_price >= 0 else 0.0,
        "details": full_details[:255],
    }

    payload = json.dumps({"stock_movement": mv_body}).encode("utf-8")
    data, _ = _http_json(
        f"{API_BASE}/stock_movements",
        method="POST",
        headers=headers,
        data=payload,
        timeout=30,
    )
    return str(data.get("id") or "")


def rebuild_catalogue_from_items(raw_items: list[dict], args: argparse.Namespace) -> None:
    categories_path = ROOT / "categories.json"
    category_map: dict[str, str] = {}
    if categories_path.exists():
        category_map = json.loads(categories_path.read_text(encoding="utf-8"))

    rows: list[tuple[str, str, str, str, int | float, int | float]] = []
    for item in raw_items:
        if item.get("active") is False:
            continue
        code = (item.get("item_code") or "").strip()
        desc = (item.get("description") or "").strip()
        if not code or not desc:
            continue
        category = extract_category(item, code, category_map)
        barcode = (item.get("barcode") or "").strip()
        qty = normalize_number(item.get("quantity_in_stock"))
        price = extract_sales_price(item)
        rows.append((code, desc, category, barcode, qty, price))

    if not rows:
        print("Warning: 0 active items returned during post-push rebuild; skipping index.html update.", file=sys.stderr)
        return

    rows.sort(key=lambda r: (r[2].lower(), r[0].lower()))
    products = [[code, desc, category, barcode, qty] for code, desc, category, barcode, qty, _ in rows]
    prices = [price for *_, price in rows]

    template_path = ROOT / "template.html"
    output_path = ROOT / "index.html"
    fingerprint_path = ROOT / ".data-fingerprint"
    stock_sync_url = (os.environ.get("STOCK_SYNC_URL") or "").strip()
    stock_sync_token = (os.environ.get("STOCK_SYNC_TOKEN") or "").strip()
    template_text = template_path.read_text(encoding="utf-8")

    new_fingerprint = compute_fingerprint(
        products=products,
        prices=prices,
        template_text=template_text,
        title=args.title,
        view_code=args.view_code,
        price_code=args.price_code,
        stock_code=args.stock_code,
        order_code=args.order_code,
        stock_sync_url=stock_sync_url,
        stock_sync_token=stock_sync_token,
    )
    old_fingerprint = fingerprint_path.read_text(encoding="utf-8").strip() if fingerprint_path.exists() else ""
    if old_fingerprint == new_fingerprint and output_path.exists():
        print("Catalogue fingerprint unchanged after push.")
        return

    count = render_catalog(
        products=products,
        prices=prices,
        template_path=template_path,
        output_path=output_path,
        title=args.title,
        view_code=args.view_code,
        price_code=args.price_code,
        stock_code=args.stock_code,
        order_code=args.order_code,
        stock_sync_url=stock_sync_url,
        stock_sync_token=stock_sync_token,
    )
    fingerprint_path.write_text(new_fingerprint + "\n", encoding="utf-8")
    print(f"Rebuilt index.html with {count} products after Sage push.")


def write_step_summary(batch_id: str, results: list[dict], dry_run: bool) -> None:
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary_path:
        return
    adjusted = sum(1 for r in results if r["result"] == "Adjusted")
    matched = sum(1 for r in results if r["result"] == "Matched Sage")
    errors = sum(1 for r in results if str(r["result"]).startswith("Error"))
    mode_tag = " (DRY RUN)" if dry_run else ""

    lines = [
        f"## Stock Take Push to Sage{mode_tag} — `{batch_id}`",
        "",
        f"- **Processed:** {len(results)} item(s) · **Adjusted:** {adjusted} · **Matched Sage:** {matched} · **Errors:** {errors}",
        "",
        "| Code | Description | Sage Before | Counted | Same-Day Sales | Adjustment | Sage After | By | Result |",
        "|---|---|---:|---:|---:|---:|---:|---|---|",
    ]
    for r in results:
        sign = "+" if r["adjustment"] > 0 else ""
        lines.append(
            f"| `{r['code']}` | {r['desc'][:45]} | {r['sageBefore']} | {r['countedQty']} | "
            f"{r['sameDaySales']} | {sign}{r['adjustment']} | {r['sageAfter']} | {r['by']} | {r['result']} |"
        )
    with open(summary_path, "a", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def main() -> None:
    parser = argparse.ArgumentParser(description="Push pending Stock Take counts to Sage Accounting Ireland.")
    parser.add_argument("--dry-run", action="store_true", help="Calculate adjustments without posting to Sage or clearing Sheet.")
    parser.add_argument("--no-save-secret", action="store_true", help="Do not save rotated SAGE_REFRESH_TOKEN to GitHub Secrets.")
    parser.add_argument("--title", default=os.environ.get("CATALOG_TITLE") or "Electric Power Tool Co. Ltd.")
    parser.add_argument("--view-code", default=os.environ.get("CATALOG_VIEW_CODE") or "EPT100")
    parser.add_argument("--price-code", default=os.environ.get("CATALOG_PRICE_CODE") or "EPT749")
    parser.add_argument("--stock-code", default=os.environ.get("CATALOG_STOCK_CODE") or "EPT500")
    parser.add_argument("--order-code", default=os.environ.get("CATALOG_ORDER_CODE") or "EPT900")
    args = parser.parse_args()

    sync_url = (os.environ.get("STOCK_SYNC_URL") or "").strip()
    sync_token = (os.environ.get("STOCK_SYNC_TOKEN") or "").strip()
    if not sync_url or not sync_token:
        raise SystemExit("Missing STOCK_SYNC_URL or STOCK_SYNC_TOKEN environment variable.")

    active_counts = fetch_active_counts(sync_url, sync_token)
    if not active_counts:
        print("No pending stock counts in Active Counts — nothing to push to Sage.")
        return

    print(f"Found {len(active_counts)} pending stock count(s) in shared Sheet.")

    client_id = (os.environ.get("SAGE_CLIENT_ID") or "").strip()
    client_secret = (os.environ.get("SAGE_CLIENT_SECRET") or "").strip()
    refresh_token = (os.environ.get("SAGE_REFRESH_TOKEN") or "").strip()
    business_id = (os.environ.get("SAGE_BUSINESS_ID") or "").strip()

    missing = [k for k, v in [("SAGE_CLIENT_ID", client_id), ("SAGE_CLIENT_SECRET", client_secret), ("SAGE_REFRESH_TOKEN", refresh_token)] if not v]
    if missing:
        raise SystemExit(f"Missing required environment variable(s): {', '.join(missing)}")

    gh_repo = (os.environ.get("GITHUB_REPOSITORY") or "").strip()
    gh_secrets_pat = (os.environ.get("GH_SECRETS_PAT") or "").strip()
    save_secret = not args.no_save_secret
    if save_secret:
        if not gh_repo or not gh_secrets_pat:
            raise SystemExit("Missing GITHUB_REPOSITORY or GH_SECRETS_PAT.")
        verify_github_secret_access(gh_repo, gh_secrets_pat)

    client = SageClient(
        client_id=client_id,
        client_secret=client_secret,
        refresh_token=refresh_token,
        business_id=business_id,
        gh_repo=gh_repo,
        gh_secrets_pat=gh_secrets_pat,
        save_rotated_token=save_secret,
    )

    resolved_business_id = client._resolve_business_id()
    sage_items = fetch_stock_items_with_cost(client, resolved_business_id)
    by_code: dict[str, dict] = {}
    for item in sage_items:
        code = (item.get("item_code") or "").strip()
        if code:
            by_code[code] = item

    now_utc = datetime.now(timezone.utc)
    pushed_at = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    batch_id = now_utc.strftime("PUSH-%Y%m%d-%H%M")
    today_str = now_utc.strftime("%Y-%m-%d")
    ref_str = f"EPT-ST-{now_utc.strftime('%Y%m%d')}"

    results: list[dict] = []
    any_adjusted = False
    any_error = False

    for code in sorted(active_counts.keys()):
        rec = active_counts[code]
        desc = str(rec.get("desc") or "")
        counted_qty = float(normalize_number(rec.get("qty")))
        by = str(rec.get("by") or "").strip()
        counted_at_str = str(rec.get("countedAt") or "")
        counted_dt = parse_iso_utc(counted_at_str)

        sage_item = by_code.get(code)
        if not sage_item or not sage_item.get("id"):
            any_error = True
            results.append(
                {
                    "code": code,
                    "desc": desc,
                    "sageBefore": float(normalize_number(rec.get("baseQty"))),
                    "countedQty": counted_qty,
                    "countedAt": counted_at_str,
                    "sameDaySales": 0,
                    "adjustment": 0,
                    "sageAfter": float(normalize_number(rec.get("baseQty"))),
                    "by": by,
                    "movementId": "",
                    "result": "Error: Item code not found in Sage",
                    "cleared": False,
                }
            )
            continue

        item_id = str(sage_item["id"])
        live_sage_qty = float(normalize_number(sage_item.get("quantity_in_stock")))
        net_movements = fetch_movements_since(client, resolved_business_id, item_id, counted_dt)
        same_day_sales = 0.0 if net_movements == 0 else round(-net_movements, 4)  # Positive = units sold after count
        target_qty_now = max(0.0, round(counted_qty + net_movements, 4))
        adjustment = round(target_qty_now - live_sage_qty, 4)

        cost_val: float | None = None
        for cost_key in ("cost_price", "last_cost_price", "average_cost_price"):
            raw_c = sage_item.get(cost_key)
            if raw_c is not None:
                c_num = float(normalize_number(raw_c))
                if c_num > 0:
                    cost_val = c_num
                    break

        if adjustment == 0:
            print(f"[MATCH]  {code}: Sage={live_sage_qty}, Counted={counted_qty}, Post-count moves={net_movements} -> adj=0")
            results.append(
                {
                    "code": code,
                    "desc": desc or str(sage_item.get("description") or ""),
                    "sageBefore": live_sage_qty,
                    "countedQty": counted_qty,
                    "countedAt": counted_at_str,
                    "sameDaySales": same_day_sales,
                    "adjustment": 0,
                    "sageAfter": live_sage_qty,
                    "by": by,
                    "movementId": "",
                    "result": "Matched Sage",
                    "cleared": True,
                }
            )
            continue

        who_part = f" by {by}" if by else ""
        details = f"Stock take{who_part}: counted {counted_qty:g}, Sage {live_sage_qty:g} -> {target_qty_now:g}"
        if net_movements != 0:
            details += f" (post-count moves {net_movements:+g})"

        if args.dry_run:
            print(f"[DRYRUN] {code}: Sage={live_sage_qty}, Counted={counted_qty}, Post-count moves={net_movements} -> adj={adjustment:+g}")
            results.append(
                {
                    "code": code,
                    "desc": desc or str(sage_item.get("description") or ""),
                    "sageBefore": live_sage_qty,
                    "countedQty": counted_qty,
                    "countedAt": counted_at_str,
                    "sameDaySales": same_day_sales,
                    "adjustment": adjustment,
                    "sageAfter": target_qty_now,
                    "by": by,
                    "movementId": "DRY-RUN",
                    "result": "Dry Run",
                    "cleared": False,
                }
            )
            continue

        try:
            mv_id = post_stock_movement(
                client,
                resolved_business_id,
                stock_item_id=item_id,
                date_str=today_str,
                quantity=adjustment,
                cost_price=cost_val,
                reference=ref_str,
                details=details,
            )
            any_adjusted = True
            print(f"[PUSHED] {code}: Sage={live_sage_qty} -> {target_qty_now} (adj {adjustment:+g}, mv={mv_id})")
            results.append(
                {
                    "code": code,
                    "desc": desc or str(sage_item.get("description") or ""),
                    "sageBefore": live_sage_qty,
                    "countedQty": counted_qty,
                    "countedAt": counted_at_str,
                    "sameDaySales": same_day_sales,
                    "adjustment": adjustment,
                    "sageAfter": target_qty_now,
                    "by": by,
                    "movementId": mv_id,
                    "result": "Adjusted",
                    "cleared": True,
                }
            )
        except Exception as exc:  # noqa: BLE001
            any_error = True
            full_err = str(exc).replace("\n", " ")
            err_msg = full_err[:240]
            print(f"[ERROR]  {code}: {full_err}", file=sys.stderr)
            results.append(
                {
                    "code": code,
                    "desc": desc or str(sage_item.get("description") or ""),
                    "sageBefore": live_sage_qty,
                    "countedQty": counted_qty,
                    "countedAt": counted_at_str,
                    "sameDaySales": same_day_sales,
                    "adjustment": adjustment,
                    "sageAfter": live_sage_qty,
                    "by": by,
                    "movementId": "",
                    "result": f"Error: {err_msg}",
                    "cleared": False,
                }
            )

    write_step_summary(batch_id, results, args.dry_run)

    if args.dry_run:
        print(f"Dry run complete for {len(results)} item(s). Sheet was NOT modified.")
        return

    post_complete_push(sync_url, sync_token, batch_id, pushed_at, results)
    print(f"Logged {len(results)} item(s) to Push Log ({batch_id}) and cleared succeeded Active Counts.")

    if any_adjusted:
        print("Re-fetching Sage stock items to update index.html immediately...")
        fresh_items = fetch_stock_items_with_cost(client, resolved_business_id)
        rebuild_catalogue_from_items(fresh_items, args)

    if any_error:
        raise SystemExit("Push completed with one or more item errors (failed items kept in Active Counts).")


if __name__ == "__main__":
    main()
