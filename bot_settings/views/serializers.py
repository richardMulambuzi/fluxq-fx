"""Request serializers for bot settings endpoints."""
from rest_framework import serializers


class EmailSerializer(serializers.Serializer):
    email = serializers.EmailField()


class SymbolSerializer(serializers.Serializer):
    symbol = serializers.CharField(max_length=10)
