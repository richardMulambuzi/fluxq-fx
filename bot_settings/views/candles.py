"""Candle read and delete endpoints."""
import json
from datetime import datetime

import pytz
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from drf_yasg import openapi
from drf_yasg.utils import swagger_auto_schema
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated

from bot_settings.views.serializers import SymbolSerializer
from forex.clickhouse.connection import get_clickhouse_client


# delete candles from database
@swagger_auto_schema(method='DELETE', 
    request_body=openapi.Schema(
        type=openapi.TYPE_OBJECT,
        properties={
            'symbol': openapi.Schema(type=openapi.TYPE_STRING),
        }
    )
)
@api_view(['DELETE'])
@permission_classes([IsAuthenticated])
@csrf_exempt
def delete_candles(request):
    if request.method == 'DELETE':
        try:
            client = get_clickhouse_client()
            # Parse JSON data from the request
            data = json.loads(request.body)
            symbol = data.get('symbol')

            if not symbol:
                return JsonResponse({"error": "symbol is required"}, status=400)

            # Resolve the symbol through a fixed allowlist — the raw value is
            # NEVER interpolated into SQL (arbitrary table access).
            symbol_table_map = {
                "EUR/USD": "eurousd",
                "Gold/USD": "gold_candles",
                "V75": "v75_candles",
                "US30": "us30_candles",
            }
            table_name = symbol_table_map.get(symbol)
            if table_name is None:
                return JsonResponse({"error": "symbol not supported"}, status=400)

            # table_name comes from the fixed allowlist above — safe to insert.
            result = client.query(
                "TRUNCATE TABLE {table_name};".format(table_name=table_name)
            )
            if result:
                response = result.result_set
                return JsonResponse({" Data deleted successfully, response ": response}, status=200)
            else:
                return JsonResponse({"error": "symbol not found"}, status=404)

        except Exception as e:
            return JsonResponse({"error": str(e)}, status=500)

    return JsonResponse({"error": "Invalid HTTP method"}, status=405)


@swagger_auto_schema(
    method='GET',
    query_serializer=SymbolSerializer,  # Use query_serializer for GET requests
    responses={200: openapi.Response('Success')}
)
@api_view(['GET'])
@permission_classes([IsAuthenticated])
@csrf_exempt
def get_candles(request):
    if request.method == 'GET':
        try:
            client = get_clickhouse_client()
            # Access query parameters
            symbol = request.query_params.get('symbol')

            if not symbol:
                return JsonResponse({"error": "symbol is required"}, status=400)

            # Resolve the symbol through a fixed allowlist — the raw value is
            # NEVER interpolated into SQL (previously allowed reading ANY
            # table, e.g. userdetails.token).
            symbol_table_map = {
                "EUR/USD": "eurousd",
                "Gold/USD": "gold_candles",
                "V75": "v75_candles",
                "US30": "us30_candles",
            }
            table_name = symbol_table_map.get(symbol)
            if table_name is None:
                return JsonResponse({"error": "symbol not supported"}, status=400)

            # table_name comes from the fixed allowlist above — safe to insert.
            result = client.query(
                """
                WITH ranked_data AS (
                SELECT 
                    toTimeZone(timestamp, 'Africa/Maputo') AS timestamp, 
                    open, 
                    high, 
                    low, 
                    close,
                    ROW_NUMBER() OVER (PARTITION BY timestamp ORDER BY timestamp ASC) AS rn
                FROM {table_name}
                WHERE timestamp <= toTimeZone(now(), 'Africa/Maputo') -- Filter up to current time in CAT
            )
            SELECT timestamp, open, high, low, close
            FROM ranked_data
            WHERE rn = 1
            ORDER BY timestamp ASC
                """.format(table_name=table_name)
            )


            if result:
                data = result.result_set
                # print(data)
                cat_timezone = pytz.timezone('Africa/Harare')

                formatted_data = []
                for entry in data:
                    dt_naive = datetime.strptime(entry[0].strftime("%Y-%m-%d %H:%M:%S"), "%Y-%m-%d %H:%M:%S")

                    # Attach the CAT timezone to the datetime object
                    dt_cat = cat_timezone.localize(dt_naive)

                    # Convert the timezone-aware datetime to a Unix timestamp
                    timestamp = int(dt_cat.timestamp())

                    formatted_data.append({
                        "time": timestamp,
                        "open": entry[1],
                        "high": entry[2],
                        "low": entry[3],
                        "close": entry[4],
                    })

                # Converting to JSON format for use in chat
                json_data = json.dumps(formatted_data, indent=4)
                # print(json_data)
                return JsonResponse({"data": json_data}, status=200)
            else:
                return JsonResponse({"error": "Token not found"}, status=404)

        except Exception as e:
            return JsonResponse({"error": str(e)}, status=500)

    return JsonResponse({"error": "Invalid HTTP method"}, status=405)


@swagger_auto_schema(
    method='GET',
    query_serializer=SymbolSerializer,  # Use query_serializer for GET requests
    responses={200: openapi.Response('Success')}
)
@api_view(['GET'])
@permission_classes([IsAuthenticated])
@csrf_exempt
def get_latest_candle(request):
    if request.method == 'GET':
        try:
            client = get_clickhouse_client()
            # Access query parameters
            symbol = request.query_params.get('symbol')

            if not symbol:
                return JsonResponse({"error": "Symbol is required"}, status=400)

            # Resolve the symbol through a fixed allowlist — the raw value is
            # NEVER interpolated into SQL (previously allowed reading ANY
            # table, e.g. userdetails.token).
            symbol_table_map = {
                "EUR/USD": "eurousd",
                "Gold/USD": "gold_candles",
                "V75": "v75_candles",
                "US30": "us30_candles",
            }
            table_name = symbol_table_map.get(symbol)
            if table_name is None:
                return JsonResponse({"error": "symbol not supported"}, status=400)

            # Fetch the latest candle from the database (allowlisted table)
            result = client.query(
                """
                SELECT 
                    toTimeZone(timestamp, 'Africa/Harare') AS timestamp, 
                    open, 
                    high, 
                    low, 
                    close
                FROM {table_name}
                ORDER BY timestamp DESC
                LIMIT 1
                """.format(table_name=table_name)
            )

            if result:
                data = result.result_set
                if data:
                    entry = data[0]  # Get the first (and only) row

                    # Convert the timestamp to a Unix timestamp
                    dt_naive = datetime.strptime(entry[0].strftime("%Y-%m-%d %H:%M:%S"), "%Y-%m-%d %H:%M:%S")
                    cat_timezone = pytz.timezone('Africa/Maputo')
                    dt_cat = cat_timezone.localize(dt_naive)
                    timestamp = int(dt_cat.timestamp())

                    # Format the candle data
                    candle = {
                        "time": timestamp,
                        "open": entry[1],
                        "high": entry[2],
                        "low": entry[3],
                        "close": entry[4],
                    }

                    return JsonResponse({"data": candle}, status=200)
                else:
                    return JsonResponse({"error": "No data found"}, status=404)
            else:
                return JsonResponse({"error": "Query failed"}, status=500)

        except Exception as e:
            return JsonResponse({"error": str(e)}, status=500)

    return JsonResponse({"error": "Invalid HTTP method"}, status=405)
