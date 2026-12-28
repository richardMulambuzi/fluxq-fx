"""User trading state, strategy, symbol selection and token endpoints."""
import json

from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from drf_yasg import openapi
from drf_yasg.utils import swagger_auto_schema
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated

from auth_app.decorators import jwt_required_async
from bot_settings.views.serializers import EmailSerializer
from forex.clickhouse.connection import get_clickhouse_client


# Saving user token to the database and strategy
@csrf_exempt
@jwt_required_async
async def save_token_and_strategy(request):
    client = get_clickhouse_client()
    # name = request.query_params.get('name', None)
    if request.method == 'POST':
        try:

            client.command("""
                CREATE TABLE IF NOT EXISTS userdetails (
                    email String,
                    -- Legacy Deriv broker token column (Security Gate 1 #19):
                    -- retained for read-compat with the decommissioned
                    -- analysis_module flow (SELECT token FROM userdetails);
                    -- no longer written by this view.
                    token String,
                    strategy String,
                    trading String,
                    trading_today String,
                    balance Float32,
                    balance_today Float32, 
                    created_at DateTime,
                    started_at DateTime
                ) ENGINE = MergeTree()
                ORDER BY (email);
            """)
            # Parse JSON data from the request
            data = json.loads(request.body)

            # NOTE (Security Gate 1 #19): the Deriv broker token is no longer
            # persisted. The request may still carry a 'token' field for
            # backward compatibility with older clients — it is accepted and
            # ignored.
            email = data.get('email')
            strategy = data.get('strategy')
            trading = data.get('trading')

            # Validate input
            if not strategy or not email:
                return JsonResponse({"error": "Email and strategy are required"}, status=400)

            # Check if the user exists in the database (parameterized query)
            result = client.query(
                """
                SELECT COUNT(*)
                FROM userdetails
                WHERE email = %(email)s
                """,
                {"email": email},
            )
            row_data = result.result_set
            count = row_data[0][0] if row_data else 0

            if count > 0:
                # Update the strategy (token is no longer persisted — Deriv
                # broker decommissioned, Security Gate 1 #19).
                client.command(
                    """
                    ALTER TABLE userdetails UPDATE strategy = %(strategy)s
                    WHERE email = %(email)s
                    """,
                    {"strategy": strategy, "email": email},
                )
            else:
                # Legacy broker balance API removed — record 0.0 until the
                # cTrader account integration provides a balance source.
                account_balance = 0.0
                # Insert new data if the user doesn't exist (parameterized;
                # token column intentionally omitted — Security Gate 1 #19)
                client.command(
                    """
                    INSERT INTO userdetails (email, strategy, trading, balance, balance_today, created_at)
                    VALUES (%(email)s, %(strategy)s, %(trading)s, %(account_balance)s, %(account_balance)s, NOW())
                    """,
                    {
                        "email": email,
                        "strategy": strategy,
                        "trading": str(trading),
                        "account_balance": account_balance,
                    },
                )

            return JsonResponse({"message": "Data saved successfully"}, status=201)

        except Exception as e:
            return JsonResponse({"error": str(e)}, status=500)

    return JsonResponse({"error": "Invalid HTTP method"}, status=405)


# Updating the trading status of the user
@swagger_auto_schema(method='PUT', 
    request_body=openapi.Schema(
        type=openapi.TYPE_OBJECT,
        properties={
            'email': openapi.Schema(type=openapi.TYPE_STRING),
            'trading': openapi.Schema(type=openapi.TYPE_BOOLEAN)
        }
    )
)
@api_view(['PUT'])
@permission_classes([IsAuthenticated])
@csrf_exempt
def update_trading_status(request):
    if request.method == 'PUT':
        try:
            client = get_clickhouse_client()
            # Parse JSON data from the request
            data = json.loads(request.body)
            email = data.get('email')
            trading = data.get('trading')

            # Validate input
            if not email or trading is None:
                return JsonResponse({"error": "Token, email and trading status are required"}, status=400)

            # Update the trading status in ClickHouse (parameterized)
            if trading:
                client.command(
                    """
                    ALTER TABLE userdetails UPDATE trading = %(trading)s, started_at = NOW()
                    WHERE email = %(email)s
                    """,
                    {"trading": str(trading), "email": email},
                )
            else:
                client.command(
                    """
                    ALTER TABLE userdetails UPDATE trading = %(trading)s
                    WHERE email = %(email)s
                    """,
                    {"trading": str(trading), "email": email},
                )

            return JsonResponse({"message": "Trading status updated successfully"}, status=200)

        except Exception as e:
            return JsonResponse({"error": str(e)}, status=500)

    return JsonResponse({"error": "Invalid HTTP method"}, status=405)


# Getting the time the user allowed the bot to start trading
@swagger_auto_schema(
    method='GET',
    query_serializer=EmailSerializer,  # Use query_serializer for GET requests
    responses={200: openapi.Response('Success')}
)
@api_view(['GET'])
@permission_classes([IsAuthenticated])
@csrf_exempt
def get_start_time(request):
    if request.method == 'GET':
        try:
            client = get_clickhouse_client()
            # Access query parameters
            email = request.query_params.get('email')

            if not email:
                return JsonResponse({"error": "email is required"}, status=400)

            # Fetch the start_time from the database (parameterized query)
            result = client.query(
                """
                SELECT started_at, trading
                FROM userdetails 
                WHERE email = %(email)s
                """,
                {"email": email},
            )
            
            if result:
                data = result.result_set[0]
                timestamp = data[0]
                trading = data[1]
                formatted_timestamp = timestamp.isoformat()
                return JsonResponse({"start_time": formatted_timestamp, 'trading':trading}, status=200)
            else:
                return JsonResponse({"error": "Token not found"}, status=404)

        except Exception as e:
            return JsonResponse({"error": str(e)}, status=500)

    return JsonResponse({"error": "Invalid HTTP method"}, status=405)


# Getting the strategy that the user selected
@swagger_auto_schema(
    method='GET',
    query_serializer=EmailSerializer,  # Use query_serializer for GET requests
    responses={200: openapi.Response('Success')}
)
@api_view(['GET'])
@permission_classes([IsAuthenticated])
@csrf_exempt
def get_strategy(request):
    if request.method == 'GET':
        try:
            client = get_clickhouse_client()
            # Parse JSON data from the request
            email = request.query_params.get('email')

            if not email:
                return JsonResponse({"error": "email is required"}, status=400)

            # Fetch the strategy from the database (parameterized query)
            result = client.query(
                """
                SELECT strategy
                FROM userdetails 
                WHERE email = %(email)s
                """,
                {"email": email},
            )
            
            if result:
                data = result.result_set[0]
                strategy= data[0]
                return JsonResponse({"strategy": strategy}, status=200)
            else:
                return JsonResponse({"error": "Token not found"}, status=404)

        except Exception as e:
            return JsonResponse({"error": str(e)}, status=500)

    return JsonResponse({"error": "Invalid HTTP method"}, status=405)


# Saving symbols 
@swagger_auto_schema(method='post', 
    request_body=openapi.Schema(
        type=openapi.TYPE_OBJECT,
        properties={
            'email': openapi.Schema(type=openapi.TYPE_STRING),
            'token': openapi.Schema(type=openapi.TYPE_STRING),
            'symbol': openapi.Schema(type=openapi.TYPE_STRING),
        }
    )
)
@api_view(['POST'])
@permission_classes([IsAuthenticated])
@csrf_exempt
def save_symbols(request):
    if request.method == 'POST':
        try:
            client = get_clickhouse_client()
            client.command("""
                CREATE TABLE IF NOT EXISTS symbols (
                    email String,
                    -- Legacy Deriv broker token column (Security Gate 1 #19):
                    -- retained for read-compat with the decommissioned
                    -- analysis_module flow (SELECT ... WHERE token = ...);
                    -- no longer written by this view.
                    token String,
                    symbol String,
                    created_at DateTime
                ) ENGINE = MergeTree()
                ORDER BY (email);
            """)
            # Parse JSON data from the request
            data = json.loads(request.body)

            # NOTE (Security Gate 1 #19): the Deriv broker token is no longer
            # persisted. A 'token' field in the request is accepted and
            # ignored for backward compatibility with older clients.
            email = data.get('email')
            symbols = data.get('symbols')  # Expecting an array of symbols

            # Validate input
            if not email or not symbols:
                return JsonResponse({"error": "email and symbols are required"}, status=400)
            if not isinstance(symbols, list):
                return JsonResponse({"error": "Symbols must be a list"}, status=400)

            # Prepare and execute bulk insertion (parameterized; token column
            # intentionally omitted — Security Gate 1 #19)
            for symbol in symbols:
                client.command(
                    """
                    INSERT INTO symbols (email, symbol, created_at) 
                    VALUES (%(email)s, %(symbol)s, NOW())
                    """,
                    {"email": email, "symbol": symbol},
                )

            return JsonResponse({"message": "Data saved successfully"}, status=200)

        except Exception as e:
            return JsonResponse({"error": str(e)}, status=500)

    return JsonResponse({"error": "Invalid HTTP method"}, status=405)


# Getting symbols that the user selected
@swagger_auto_schema(
    method='GET',
    query_serializer=EmailSerializer,  # Use query_serializer for GET requests
    responses={200: openapi.Response('Success')}
)
@api_view(['GET'])
@permission_classes([IsAuthenticated])
@csrf_exempt
def get_symbol(request):
    if request.method == 'GET':
        try:
            client = get_clickhouse_client()
            email = request.query_params.get('email')

            if not email:
                return JsonResponse({"error": "email is required"}, status=400)

            # Ensure table exists (no rows → empty result, not a crash)
            client.command("""
                CREATE TABLE IF NOT EXISTS symbols (
                    email String,
                    token String,
                    symbol String,
                    created_at DateTime
                ) ENGINE = MergeTree()
                ORDER BY (email);
            """)

            result = client.query(
                """
                SELECT symbol
                FROM symbols
                WHERE email = %(email)s
                """,
                {"email": email},
            )
            symbol = result.result_set if result else []
            return JsonResponse({"symbol": symbol}, status=200)

        except Exception as e:
            return JsonResponse({"error": str(e)}, status=500)

    return JsonResponse({"error": "Invalid HTTP method"}, status=405)


# dELETING SYMBOLS FROM THE DATABASE from the database
@swagger_auto_schema(method='DELETE', 
    request_body=openapi.Schema(
        type=openapi.TYPE_OBJECT,
        properties={
            'email': openapi.Schema(type=openapi.TYPE_STRING),
            'symbol': openapi.Schema(type=openapi.TYPE_STRING),
        }
    )
)
@api_view(['DELETE'])
@permission_classes([IsAuthenticated])
@csrf_exempt
def delete_symbol(request):
    if request.method == 'DELETE':
        try:
            client = get_clickhouse_client()
            data = json.loads(request.body)
            email = data.get('email')
            symbol = data.get('symbol') or data.get('index')

            if not email:
                return JsonResponse({"error": "email is required"}, status=400)

            # Ensure table exists
            client.command("""
                CREATE TABLE IF NOT EXISTS symbols (
                    email String,
                    token String,
                    symbol String,
                    created_at DateTime
                ) ENGINE = MergeTree()
                ORDER BY (email);
            """)

            client.command(
                """
                ALTER TABLE symbols DELETE WHERE symbol = %(symbol)s AND email = %(email)s
                """,
                {"symbol": symbol, "email": email},
            )
            return JsonResponse({"message": "deleted"}, status=200)

        except Exception as e:
            return JsonResponse({"error": str(e)}, status=500)

    return JsonResponse({"error": "Invalid HTTP method"}, status=405)
