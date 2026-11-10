"""Shared database helpers."""
import os

import psycopg2
from dotenv import load_dotenv

load_dotenv()


def get_db_connection():
    database_url = os.getenv("DATABASE_URL")
    if not database_url:
        raise ValueError("DATABASE_URL is not set (see README 'Environment Variables').")
    return psycopg2.connect(database_url)


def get_merchant_id() -> int:
    """The dim_merchants.merchant_id these API credentials belong to."""
    value = os.getenv("MERCHANT_ID")
    if not value:
        raise ValueError("MERCHANT_ID is not set (see README 'Environment Variables').")
    return int(value)
