from types import SimpleNamespace

from django.test import SimpleTestCase

from individual.reporting import location_levels


def place(type_, code, name, parent=None):
    return SimpleNamespace(type=type_, code=code, name=name, parent=parent)


class LocationLevelsTest(SimpleTestCase):
    def test_village_gives_every_level(self):
        district = place("R", "105", "Likoma")
        village = place("V", "105010704", "Chamba",
                        place("W", "1050107", "Nkhwemba", place("D", "10501", "Mkumpha", district)))

        self.assertEqual(location_levels(village), {
            "district": {"code": "105", "name": "Likoma"},
            "ta": {"code": "10501", "name": "Mkumpha"},
            "gvh": {"code": "1050107", "name": "Nkhwemba"},
            "village": {"code": "105010704", "name": "Chamba"},
        })

    def test_higher_location_leaves_lower_levels_empty(self):
        levels = location_levels(place("D", "10501", "Mkumpha", place("R", "105", "Likoma")))

        self.assertEqual(levels["ta"], {"code": "10501", "name": "Mkumpha"})
        self.assertIsNone(levels["gvh"])
        self.assertIsNone(levels["village"])

    def test_no_location(self):
        self.assertEqual(location_levels(None), {"district": None, "ta": None, "gvh": None, "village": None})
