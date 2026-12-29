import unittest

from somewheria_app.services.locations import coordinates_for
from somewheria_app.services.properties import PropertyService


class CoordinatesForTestCase(unittest.TestCase):
    def test_known_address_returns_lat_lng_list(self):
        self.assertEqual(
            coordinates_for("3015 Senna Ct Orlando FL 32826"), [28.5884462, -81.1792412]
        )

    def test_match_ignores_case_spacing_and_punctuation(self):
        self.assertEqual(
            coordinates_for("10514 SUNVILLA Blvd., Orlando, FL 32817"),
            coordinates_for("10514 Sun Villa Blvd Orlando FL 32817"),
        )
        self.assertIsNotNone(coordinates_for("10514 Sun Villa Blvd Orlando FL 32817"))

    def test_unknown_or_empty_address_returns_none(self):
        for address in ("1 Nowhere Rd", "", None, "N/A", 42):
            with self.subTest(address=address):
                self.assertIsNone(coordinates_for(address))

    def test_returned_list_is_a_fresh_copy(self):
        coords = coordinates_for("3015 Senna Ct Orlando FL 32826")
        coords[0] = 0.0
        self.assertEqual(coordinates_for("3015 Senna Ct Orlando FL 32826")[0], 28.5884462)


class NormalizePropertyCoordsTestCase(unittest.TestCase):
    def setUp(self):
        self.service = PropertyService.__new__(PropertyService)

    def test_known_address_gets_coords(self):
        normalized = self.service.normalize_property(
            {"address": "3015 Senna Ct, Orlando, FL 32826"}, "prop-1"
        )
        self.assertEqual(normalized["coords"], [28.5884462, -81.1792412])

    def test_unknown_address_has_no_coords(self):
        normalized = self.service.normalize_property({"address": "1 Nowhere Rd"}, "prop-1")
        self.assertNotIn("coords", normalized)


if __name__ == "__main__":
    unittest.main()
