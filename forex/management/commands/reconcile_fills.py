from datetime import datetime, timedelta, timezone

from django.core.management.base import BaseCommand

from forex.models import TradeFill


class Command(BaseCommand):
    help = "Reconcile local TradeFill records; optionally verify against broker (open positions + closed deals)."

    def add_arguments(self, parser):
        parser.add_argument("--limit", type=int, default=500)
        parser.add_argument("--broker", default="", help="ctrader to reconcile from broker")
        parser.add_argument("--deals-days", type=int, default=7, help="days of closed-deal history to fetch; 0 means all history")
        parser.add_argument("--max-pages", type=int, default=500, help="maximum deal-list pages to fetch")

    def _merge_decision(self, fill, *, gross_profit=None, commission=None, exit_price=None, closed_at=None):
        if not fill.decision_id:
            return
        dec = fill.decision
        dp = dict(dec.payload or {})
        ex = dict(dp.get("execution") or {})
        if commission is not None:
            ex["fee"] = commission
        dp["execution"] = ex
        if gross_profit is not None:
            dp["gross_pnl"] = gross_profit
            dp["gross_profit"] = gross_profit
        total_comm = commission
        if total_comm is None:
            total_comm = ex.get("fee")
        if gross_profit is not None:
            pnl = float(gross_profit) + float(total_comm or 0.0)
            dp["pnl"] = round(pnl, 8)
            dp["pnl_usd"] = round(pnl, 8)
            dp["net_pnl"] = round(pnl, 8)
            dp["outcome"] = "win" if pnl > 0 else ("loss" if pnl < 0 else "breakeven")
        if commission is not None:
            dp["commission"] = commission
        if exit_price is not None:
            dp["exit_price"] = exit_price
        if closed_at is not None:
            dp["closed_at"] = closed_at
        dec.payload = dp
        dec.save(update_fields=["payload"])

    def handle(self, *args, **options):
        limit = max(1, min(int(options["limit"]), 5000))
        rows = list(TradeFill.objects.select_related("decision").order_by("-created_at")[:limit])
        updated = 0
        broker = (options.get("broker") or "").strip().lower()
        broker_positions = None
        opening_deals = None
        closing_deals = None
        if broker in {"ctrader", "ctrader-deals"}:
            from forex.ctrader.reconcile import reconcile_account
            now = datetime.now(timezone.utc)
            days = int(options.get("deals_days") or 7)
            from_ms = int((now - timedelta(days=days)).timestamp() * 1000) if days > 0 else 0
            to_ms = int(now.timestamp() * 1000)
            res = reconcile_account(from_timestamp_ms=from_ms, to_timestamp_ms=to_ms, max_pages=max(1, int(options.get("max_pages") or 500)))
            if res.get("status") != "success":
                self.stdout.write(self.style.WARNING(f"broker reconcile failed: {res.get('message')}"))
            else:
                broker_positions = {str(p.get("position_id")): p for p in (res.get("positions") or []) if p.get("position_id")}
                opening_deals = {}
                closing_deals = {}
                for d in (res.get("deals") or []):
                    if d.get("is_close") or d.get("close_position_detail"):
                        pid = str(d.get("position_id") or "")
                        if pid:
                            closing_deals.setdefault(pid, []).append(d)
                    else:
                        for key in (d.get("position_id"), d.get("order_id"), d.get("deal_id")):
                            if key:
                                opening_deals[str(key)] = d
                suffix = " truncated" if res.get("truncated") else ""
                self.stdout.write(self.style.SUCCESS(
                    f"broker positions={len(broker_positions)} deals={len(res.get('deals') or [])} pages={res.get('pages', 0)}{suffix}"
                ))

        for fill in rows:
            execution = (fill.payload or {}).get("execution") or {}
            broker_id = str(fill.broker_order_id or execution.get("position_id") or execution.get("order_id") or "")
            position = broker_positions.get(broker_id) if broker_positions is not None else None
            opening = opening_deals.get(broker_id) if opening_deals is not None else None
            pos_id = str(
                (position or {}).get("position_id")
                or (opening or {}).get("position_id")
                or broker_id
            )
            closing = (closing_deals or {}).get(pos_id) or []
            if broker_id and opening is None and broker_positions is not None:
                # Some executions only carry order_id; retry by position_id match.
                pos_id2 = str((position or {}).get("position_id") or broker_id)
                opening = opening_deals.get(pos_id2)
                closing = closing_deals.get(pos_id2) or closing
                pos_id = pos_id2
            if broker_positions is not None and (position is not None or opening is not None or closing):
                fill.status = TradeFill.STATUS_RECONCILED
                if opening is not None:
                    fill.fill_price = opening.get("execution_price") or fill.fill_price
                    fill.filled_volume = (
                        opening.get("filled_volume")
                        or opening.get("volume")
                        or fill.filled_volume
                        or fill.requested_volume
                    )
                    if opening.get("commission") is not None:
                        fill.fee = opening.get("commission")
                elif not fill.fill_price:
                    fill.fill_price = (position or {}).get("price") or fill.fill_price
                if position is not None:
                    if not fill.fill_price:
                        fill.fill_price = position.get("price") or fill.fill_price
                    fill.filled_volume = (
                        position.get("volume") or fill.filled_volume or fill.requested_volume
                    )
                fill.broker_order_id = pos_id or fill.broker_order_id
                payload = dict(fill.payload or {})
                if position is not None:
                    payload["broker_reconcile"] = {"position": position}
                if opening is not None:
                    payload["opening_deal"] = opening
                if closing:
                    payload["closing_deals"] = closing
                fill.payload = payload
                fill.save(update_fields=["status", "fill_price", "filled_volume", "fee", "broker_order_id", "payload", "updated_at"])
                closing_profit = [d.get("gross_profit") for d in closing if d.get("gross_profit") is not None]
                if closing:
                    gross = round(sum(float(x) for x in closing_profit), 8) if closing_profit else None
                    commissions = []
                    if opening is not None and opening.get("commission") is not None:
                        commissions.append(float(opening["commission"]))
                    for d in closing:
                        if d.get("commission") is not None:
                            commissions.append(float(d["commission"]))
                    total_comm = round(sum(commissions), 8) if commissions else None
                    exit_price = closing[-1].get("execution_price")
                    last_ts = max(
                        int(d.get("execution_timestamp") or d.get("create_timestamp") or 0) for d in closing
                    )
                    closed_at = (
                        datetime.fromtimestamp(last_ts / 1000.0, tz=timezone.utc).isoformat()
                        if last_ts else None
                    )
                    self._merge_decision(
                        fill,
                        gross_profit=gross,
                        commission=total_comm,
                        exit_price=exit_price,
                        closed_at=closed_at,
                    )
                elif opening is not None and opening.get("commission") is not None:
                    self._merge_decision(fill, commission=opening.get("commission"))
                updated += 1
                continue
            if broker_positions is not None and broker_id and fill.status == TradeFill.STATUS_PENDING:
                fill.payload = {**(fill.payload or {}), "broker_reconcile": {"missing_position": broker_id}}
                fill.save(update_fields=["payload", "updated_at"])
            if fill.status == TradeFill.STATUS_PENDING:
                broker_status = str(execution.get("status") or "").lower()
                if broker_status in {"success", "filled", "ok"}:
                    fill.status = TradeFill.STATUS_RECONCILED
                    fill.fill_price = execution.get("fill_price") or execution.get("price") or fill.fill_price
                    fill.filled_volume = execution.get("filled_volume") or execution.get("volume") or fill.filled_volume or fill.requested_volume
                    fill.broker_order_id = broker_id or fill.broker_order_id
                    fill.save(update_fields=["status", "fill_price", "filled_volume", "broker_order_id", "updated_at"])
                    updated += 1
                elif broker_status in {"rejected", "failed", "error"}:
                    fill.status = TradeFill.STATUS_REJECTED
                    fill.save(update_fields=["status", "updated_at"])
                    updated += 1
        self.stdout.write(self.style.SUCCESS(f"checked={len(rows)} updated={updated}"))
