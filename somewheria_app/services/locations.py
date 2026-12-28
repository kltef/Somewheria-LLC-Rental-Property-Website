"""Exact map coordinates for each building, looked up in Google Maps.

Add a line when a listing has a new address. Addresses without one are
located by the map from the address text, which can be far off.
"""
import re

_BY_ADDRESS = {
    "10514 Sun Villa Blvd Orlando FL 32817": (28.5990533, -81.2361148),
    "801 Orange Ave Longwood FL 32750": (28.7040616, -81.3318773),
    "817 Orange Ave Longwood FL 32750": (28.7040996, -81.3315465),
    "192 Wellington Rd Stroudsburg PA 18360": (41.0174258, -75.3187224),
    "3001 Daisy Mae Rd Orlando FL 32817": (28.5907151, -81.2282617),
    "3005 Daisy Mae Rd Orlando FL 32817": (28.5905839, -81.2279550),
    "3007 Daisy Mae Rd Orlando FL 32817": (28.5907985, -81.2283696),
    "3015 Senna Ct Orlando FL 32826": (28.5884462, -81.1792412),
}


def _key(address) -> str:
    # Ignore case, spacing and punctuation ("Sunvilla" == "Sun Villa").
    return re.sub(r"[^a-z0-9]", "", str(address or "").lower())


_LOOKUP = {_key(address): coords for address, coords in _BY_ADDRESS.items()}


def coordinates_for(address):
    """``[latitude, longitude]`` for a known address, else ``None``."""
    coords = _LOOKUP.get(_key(address))
    return list(coords) if coords else None
