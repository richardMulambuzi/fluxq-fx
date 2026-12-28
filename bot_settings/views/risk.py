"""Per-trade risk and profit/loss margin settings endpoints."""
import json

from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from drf_yasg import openapi
from drf_yasg.utils import swagger_auto_schema
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated

from bot_settings.views.serializers import EmailSerializer
from forex.clickhouse.connection import get_clickhouse_client


@swagger_auto_schema(method='post', 
    operation_id='Save risk percentage', 
    description="### Save Risk Percentage\nThis endpoint is used to save the risk percentage settings for trading strategies." ,
    request_body=openapi.Schema(
        type=openapi.TYPE_OBJECT,
        
        properties={
            'email': openapi.Schema(type=openapi.TYPE_STRING),
            'per_trade ': openapi.Schema(type=openapi.TYPE_NUMBER),
            'per_day ': openapi.Schema(type=openapi.TYPE_NUMBER),
        }
    )
)
@api_view(['POST'])
@permission_classes([IsAuthenticated])
@csrf_exempt
def save_risks(request):
    if request.method == 'POST':
        try:
            client = get_clickhouse_client()
            # Ensure the table exists
            client.command("""
                CREATE TABLE IF NOT EXISTS risk_table (
                    email String,
                    per_trade Float32,
                    per_day Float32,
                    created_at DateTime
                ) ENGINE = MergeTree()
                ORDER BY (email);
            """)

            # Parse JSON data from the request
            data = json.loads(request.body)
            day = data.get('per_day')
            email = data.get('email')
            trade = data.get('per_trade')

            # Validate input
            if not email or day is None:
                return JsonResponse({"error": "Email, day, and trade risks are required"}, status=400)
            
            if trade is None:
                trade = 1
                # setting default risk per trade to 1

            # Fetch existing risks for the user
            result = client.query(
                "SELECT per_trade, per_day FROM risk_table WHERE email = %(email)s",
                {"email": email}
            )
            row_data = result.result_set
            exists = len(row_data) > 0

            changes = {}

            if exists:
                # Extract the current risks
                existing_trade, existing_day = row_data[0]

                # Compare and update if necessary
                if float(existing_trade) != float(trade):
                    changes["per_trade"] = {"old": existing_trade, "new": trade}
                    client.command(
                        "ALTER TABLE risk_table UPDATE per_trade = %(trade)s WHERE email = %(email)s",
                        {"trade": trade, "email": email}
                    )

                if float(existing_day) != float(day):
                    changes["per_day"] = {"old": existing_day, "new": day}
                    client.command(
                        "ALTER TABLE risk_table UPDATE per_day = %(day)s WHERE email = %(email)s",
                        {"day": day, "email": email}
                    )
            else:
                # Insert new risks for the user if they don't exist
                client.command(
                    """
                    INSERT INTO risk_table (email, per_trade, per_day, created_at)
                    VALUES (%(email)s, %(trade)s, %(day)s, NOW())
                    """,
                    {"email": email, "trade": trade, "day": day}
                )
                changes["new_entry"] = {"per_trade": trade, "per_day": day}

            if changes:
                # Notify the user about what has changed
                return JsonResponse({"message": "Risks updated successfully", "changes": changes}, status=200)

            return JsonResponse({"message": "No changes were made, risks are already up to date"}, status=200)

        except Exception as e:
            # Handle server errors
            return JsonResponse({"error": f"Internal server error: {str(e)}"}, status=500)

    return JsonResponse({"error": "Invalid HTTP method"}, status=405)


# getting risk data from database
@swagger_auto_schema(
    method='GET',
    query_serializer=EmailSerializer,  # Use query_serializer for GET requests
    responses={200: openapi.Response('Success')}
)
@api_view(['GET'])
@permission_classes([IsAuthenticated])
@csrf_exempt
def get_risks(request):
    if request.method == 'GET':
        try:
            client = get_clickhouse_client()
            # Access query parameters
            email = request.query_params.get('email')

            if not email:
                return JsonResponse({"error": "email is required"}, status=400)

            # Fetch the strategy from the database (parameterized query)
            result = client.query(
                """
                SELECT per_trade, per_day
                FROM risk_table
                WHERE email = %(email)s
                """,
                {"email": email},
            )
            if result:
                risks = result.result_set[0]
                return JsonResponse({"risks": risks}, status=200)
            else:
                return JsonResponse({"error": "email not found"}, status=404)

        except Exception as e:
            return JsonResponse({"error": str(e)}, status=500)

    return JsonResponse({"error": "Invalid HTTP method"}, status=405)


@swagger_auto_schema(method='post', 
    request_body=openapi.Schema(
        type=openapi.TYPE_OBJECT,
        properties={
            'email': openapi.Schema(type=openapi.TYPE_STRING),
            'max_loss_per_day': openapi.Schema(type=openapi.TYPE_NUMBER),
            'overall_loss': openapi.Schema(type=openapi.TYPE_NUMBER),
            'max_win_per_day': openapi.Schema(type=openapi.TYPE_NUMBER),
            'overall_win': openapi.Schema(type=openapi.TYPE_NUMBER),
            'start_date': openapi.Schema(type=openapi.TYPE_STRING),
            'stop_date': openapi.Schema(type=openapi.TYPE_STRING)
        }
    )
)
@api_view(['POST'])
@permission_classes([IsAuthenticated])
@csrf_exempt
def profit_and_loss_margin(request):
    if request.method == 'POST':
        try:
            client = get_clickhouse_client()
            # Ensure the table exists
            client.command("""
                CREATE TABLE IF NOT EXISTS start_stop_table (
                    email String,
                    start_date DateTime,
                    stop_date DateTime,
                    loss_per_day Float32,
                    overall_loss Float32,
                    win_per_day Float32,
                    overall_win Float32,
                    created_at DateTime
                ) ENGINE = MergeTree()
                ORDER BY (email);
            """)


            #Parse JSON data from the request
            data = json.loads(request.body)

            email = data.get('email')
            loss_per_day = data.get('max_loss_per_day')
            overall_loss = data.get('overall_loss')
            win_per_day = data.get('max_win_per_day')
            overall_win = data.get('overall_win')
            start_date = data.get('start_date')
            stop_date = data.get('stop_date')

            # Validate input
            if not email or not  stop_date or loss_per_day is None or overall_loss is None or win_per_day is None or overall_win is None:
                return JsonResponse({
                    "error": "Email, start_date, loss_per_day, overall_loss, win_per_day, and overall_win are required"
                }, status=400)

            # Fetch existing details for the user (parameterized query)
            result = client.query(
                """
                SELECT start_date, stop_date, loss_per_day, overall_loss, win_per_day, overall_win
                FROM start_stop_table
                WHERE email = %(email)s
                """,
                {"email": email},
            )
            # print(result.result_set)
            changes = {}

            if result :
                if result.result_set:
                    row_data = result.result_set[0]

                    # Extract the current settings
                    existing_start_date = row_data[0]
                    existing_stop_date = row_data[1]
                    existing_loss_per_day = row_data[2]
                    existing_overall_loss = row_data[3] 
                    existing_win_per_day = row_data[4]
                    existing_overall_win = row_data[5]

                    # Compare and update if necessary
                    if existing_start_date != start_date:
                        changes["start_date"] = {"old": str(existing_start_date), "new": str(start_date)}
                        client.command(
                            "ALTER TABLE start_stop_table UPDATE start_date = %(start_date)s WHERE email = %(email)s",
                            {"start_date": start_date, "email": email}
                        )

                    if existing_stop_date != stop_date:
                        changes["stop_date"] = {"old": str(existing_stop_date), "new": str(stop_date)}
                        client.command(
                            "ALTER TABLE start_stop_table UPDATE stop_date = %(stop_date)s WHERE email = %(email)s",
                            {"stop_date": stop_date, "email": email}
                        )


                    if float(existing_loss_per_day) != float(loss_per_day):
                        changes["loss_per_day"] = {"old": existing_loss_per_day, "new": loss_per_day}
                        client.command(
                            "ALTER TABLE start_stop_table UPDATE loss_per_day = %(loss_per_day)s WHERE email = %(email)s",
                            {"loss_per_day": loss_per_day, "email": email}
                        )

                    if float(existing_overall_loss) != float(overall_loss):
                        changes["overall_loss"] = {"old": existing_overall_loss, "new": overall_loss}
                        client.command(
                            "ALTER TABLE start_stop_table UPDATE overall_loss = %(overall_loss)s WHERE email = %(email)s",
                            {"overall_loss": overall_loss, "email": email}
                        )

                    if float(existing_win_per_day) != float(win_per_day):
                        changes["win_per_day"] = {"old": existing_win_per_day, "new": win_per_day}
                        client.command(
                            "ALTER TABLE start_stop_table UPDATE win_per_day = %(win_per_day)s WHERE email = %(email)s",
                            {"win_per_day": win_per_day, "email": email}
                        )

                    if float(existing_overall_win) != float(overall_win):
                        changes["overall_win"] = {"old": existing_overall_win, "new": overall_win}
                        client.command(
                            "ALTER TABLE start_stop_table UPDATE overall_win = %(overall_win)s WHERE email = %(email)s",
                            {"overall_win": overall_win, "email": email}
                        )
                else:
                    # Insert new details for the user if they don't exist
                    # (parameterized query)
                    client.query(
                        """
                        INSERT INTO start_stop_table (email, start_date, stop_date, loss_per_day, overall_loss, win_per_day, overall_win, created_at)
                        VALUES (%(email)s, %(start_date)s, %(stop_date)s, %(loss_per_day)s, %(overall_loss)s, %(win_per_day)s, %(overall_win)s, NOW())
                        """,
                        {
                            "email": email,
                            "start_date": start_date,
                            "stop_date": stop_date,
                            "loss_per_day": loss_per_day,
                            "overall_loss": overall_loss,
                            "win_per_day": win_per_day,
                            "overall_win": overall_win,
                        },
                    )
                    changes["new_entry"] = {
                        "start_date": str(start_date),
                        "loss_per_day": loss_per_day,
                        "overall_loss": overall_loss,
                        "win_per_day": win_per_day,
                        "overall_win": overall_win
                    }

                if changes:
                    # Notify the user about what has changed
                    return JsonResponse({"message": "Profit and loss margins updated successfully", "changes": changes}, status=200)

                return JsonResponse({"message": "No changes were made, settings are already up to date"}, status=200)
            else:
                return JsonResponse({"message": "No changes were made"}, status=300)
        except Exception as e:
            # Handle server errors
            return JsonResponse({"error": f"Internal server error: {str(e)}"}, status=500)

    return JsonResponse({"error": "Invalid HTTP method"}, status=405)


# getting profit and loss data data from database
@csrf_exempt
@swagger_auto_schema(
    method='GET',
    query_serializer=EmailSerializer,  # Use query_serializer for GET requests
    responses={200: openapi.Response('Success')}
)
@api_view(['GET'])
@permission_classes([IsAuthenticated])
def get_profit_and_loss_margin(request):
    if request.method == 'GET':
        try:
            client = get_clickhouse_client()
            email = request.query_params.get('email')

            if not email:
                return JsonResponse({"error": "email is required"}, status=400)

            result = client.query(
                """
                SELECT start_date, stop_date, loss_per_day, overall_loss, win_per_day, overall_win
                FROM start_stop_table
                WHERE email = %(email)s
                """,
                {"email": email},
            )
            
            if result :
                data = result.result_set[0]
                return JsonResponse({"data": data}, status=200)
            else:
                return JsonResponse({"error": "email not found"}, status=404)

        except Exception as e:
            return JsonResponse({"error": str(e)}, status=500)

    return JsonResponse({"error": "Invalid HTTP method"}, status=405)
