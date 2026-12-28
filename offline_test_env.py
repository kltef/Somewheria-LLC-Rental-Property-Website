"""Imported first by every test module so tests never reach the live property API.

The app's default PROPERTIES_API_BASE_URL is the production AWS API. This
overrides it (and anything in a local .env) with a local port nothing serves.
"""
import os

os.environ["PROPERTIES_API_BASE_URL"] = "http://127.0.0.1:9"
os.environ["PROPERTIES_API_KEY"] = ""
