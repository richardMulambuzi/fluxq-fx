"""DB-backed, UI-managed symbols catalogue endpoints."""
import json
import os

from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated

from forex.clickhouse.connection import get_clickhouse_client


def _ensure_catalogue_table(client):
    """Create symbols_catalogue table if it doesn't exist."""
    client.command("""
        CREATE TABLE IF NOT EXISTS symbols_catalogue (
            symbol String,
            name String DEFAULT '',
            description String DEFAULT '',
            spread String DEFAULT '',
            volatility String DEFAULT '',
            best_time String DEFAULT '',
            created_at DateTime DEFAULT now()
        ) ENGINE = MergeTree()
        ORDER BY (symbol)
    """)

def _seed_catalogue_from_env(client):
    """Seed catalogue from TRADING_ASSETS env var (idempotent — skips existing)."""
    assets_raw = os.environ.get("TRADING_ASSETS", "")
    if not assets_raw:
        return
    try:
        assets = json.loads(assets_raw)
        if not isinstance(assets, list):
            return
    except (json.JSONDecodeError, ValueError):
        return

    for asset in assets:
        sym = asset.get("symbol", "").strip().upper()
        if not sym:
            continue
        result = client.query(
            "SELECT symbol FROM symbols_catalogue WHERE symbol = %(sym)s",
            {"sym": sym},
        )
        if result.result_set:
            continue
        client.command(
            """INSERT INTO symbols_catalogue (symbol, name, description, spread, volatility, best_time)
               VALUES (%(symbol)s, %(name)s, %(description)s, %(spread)s, %(volatility)s, %(best_time)s)""",
            {
                "symbol": sym,
                "name": asset.get("name", ""),
                "description": asset.get("description", ""),
                "spread": asset.get("spread", ""),
                "volatility": asset.get("volatility", ""),
                "best_time": asset.get("best_time", ""),
            },
        )


@api_view(["GET"])
@permission_classes([IsAuthenticated])
@csrf_exempt
def symbols_catalogue_list(request):
    """
    GET /api/symbols/catalogue/
    Returns all symbols in the catalogue. Auto-seeds from env on first call.
    Contract: {"symbols": [{"symbol": "EURUSD", "name": "", ...}, ...]}
    """
    try:
        client = get_clickhouse_client()
        _ensure_catalogue_table(client)
        _seed_catalogue_from_env(client)
        result = client.query("SELECT symbol, name, description, spread, volatility, best_time FROM symbols_catalogue ORDER BY symbol")
        symbols = [
            {
                "symbol": row[0],
                "name": row[1],
                "description": row[2],
                "spread": row[3],
                "volatility": row[4],
                "best_time": row[5],
            }
            for row in result.result_set
        ]
        return JsonResponse({"symbols": symbols}, status=200)
    except Exception as e:
        return JsonResponse({"error": str(e)}, status=500)


@api_view(["POST"])
@permission_classes([IsAuthenticated])
@csrf_exempt
def symbols_catalogue_add(request):
    """
    POST /api/symbols/catalogue/
    Add a symbol to the catalogue. Body: {"symbol": "BTCUSD", "name": "Bitcoin", ...}
    All fields except 'symbol' are optional.
    """
    try:
        client = get_clickhouse_client()
        _ensure_catalogue_table(client)
        data = json.loads(request.body)
        sym = (data.get("symbol") or "").strip().upper()
        if not sym:
            return JsonResponse({"error": "symbol is required"}, status=400)

        existing = client.query(
            "SELECT symbol FROM symbols_catalogue WHERE symbol = %(sym)s",
            {"sym": sym},
        )
        if existing.result_set:
            return JsonResponse({"error": f"{sym} already exists"}, status=409)

        client.command(
            """INSERT INTO symbols_catalogue (symbol, name, description, spread, volatility, best_time)
               VALUES (%(symbol)s, %(name)s, %(description)s, %(spread)s, %(volatility)s, %(best_time)s)""",
            {
                "symbol": sym,
                "name": data.get("name", ""),
                "description": data.get("description", ""),
                "spread": data.get("spread", ""),
                "volatility": data.get("volatility", ""),
                "best_time": data.get("best_time", ""),
            },
        )
        return JsonResponse({"message": f"{sym} added"}, status=201)
    except Exception as e:
        return JsonResponse({"error": str(e)}, status=500)


@api_view(["DELETE"])
@permission_classes([IsAuthenticated])
@csrf_exempt
def symbols_catalogue_delete(request):
    """
    DELETE /api/symbols/catalogue/
    Remove a symbol from the catalogue. Body: {"symbol": "BTCUSD"}
    """
    try:
        client = get_clickhouse_client()
        _ensure_catalogue_table(client)
        data = json.loads(request.body)
        sym = (data.get("symbol") or "").strip().upper()
        if not sym:
            return JsonResponse({"error": "symbol is required"}, status=400)

        client.command(
            "ALTER TABLE symbols_catalogue DELETE WHERE symbol = %(sym)s",
            {"sym": sym},
        )
        return JsonResponse({"message": f"{sym} removed"}, status=200)
    except Exception as e:
        return JsonResponse({"error": str(e)}, status=500)
