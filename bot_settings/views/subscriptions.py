"""Email subscriber endpoints."""
import json

from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from drf_yasg import openapi
from drf_yasg.utils import swagger_auto_schema
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated

from forex.clickhouse.connection import get_clickhouse_client
from notifications.views import send_email


# saving subscribbers
@swagger_auto_schema(method='post', 
    operation_id='Subscribe', 
    description="### Subscribe\nThis endpoint is used to save user email to the database for subscribing." ,
    request_body=openapi.Schema(
        type=openapi.TYPE_OBJECT,
        properties={
            'email': openapi.Schema(type=openapi.TYPE_STRING),
        }
    )
)
@api_view(['POST'])
@permission_classes([IsAuthenticated])
@csrf_exempt
def Subscribe(request):
    if request.method == 'POST':
        try:
            client = get_clickhouse_client()

            # Ensure the table exists
            client.command("""
                CREATE TABLE IF NOT EXISTS subscribers(
                    email String,
                    created_at DateTime
                ) ENGINE = MergeTree()
                ORDER BY (email);
            """)

            # Parse JSON data from the request
            data = json.loads(request.body)
            email = data.get('email')

            if email is None:
                return JsonResponse({"error": "Email is required"}, status=400)

            # Check if already subscribed
            result = client.query(
                "SELECT COUNT(*) FROM subscribers WHERE email = %(email)s",
                {"email": email}
            )
            exists = result.result_set[0][0] > 0

            if exists:
                return JsonResponse({"message": "Subscriber already up to date"}, status=200)
            else:
                # Insert new subscriber
                client.command(
                    """
                    INSERT INTO subscribers (email, created_at)
                    VALUES (%(email)s, NOW())
                    """,
                    {"email": email}
                )

                # Send confirmation email
                subject = "Subscription Confirmed"
                message = "Thank you for subscribing to our updates!"
                send_result = send_email(email, subject, message)

                return JsonResponse({
                    "message": "Subscribed successfully",
                    "email_status": send_result
                }, status=200)

        except Exception as e:
            return JsonResponse({"error": f"Internal server error: {str(e)}"}, status=500)

    return JsonResponse({"error": "Invalid HTTP method"}, status=405)


# Deleting subscribe option
@swagger_auto_schema(method='DELETE', 
    request_body=openapi.Schema(
        type=openapi.TYPE_OBJECT,
        properties={
            'email': openapi.Schema(type=openapi.TYPE_STRING),
        }
    )
)
@api_view(['DELETE'])
@permission_classes([IsAuthenticated])
@csrf_exempt
def Unsubscribe(request):
    if request.method == 'DELETE':
        try:
            client = get_clickhouse_client()
            # Parse JSON data from the request
            data = json.loads(request.body)
            email = data.get('email')

            if not email:
                return JsonResponse({"error": "email is required"}, status=400)

            # Deleting users from database (parameterized query)
            result = client.query(
                """
                ALTER TABLE subscribers DELETE WHERE email = %(email)s
                """,
                {"email": email},
            )
            if result:
                email = result.result_set
                return JsonResponse({"Unsubscribed Successfully"}, status=200)
            else:
                return JsonResponse({"error": "Email not found"}, status=404)

        except Exception as e:
            return JsonResponse({"error": str(e)}, status=500)

    return JsonResponse({"error": "Invalid HTTP method"}, status=405)
