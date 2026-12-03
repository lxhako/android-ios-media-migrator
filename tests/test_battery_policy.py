import unittest
from battery_policy import parse_battery, start_policy

class BatteryPolicyTests(unittest.TestCase):
    def test_thresholds(self):
        for level in (0, 5, 9, 10):
            self.assertEqual(start_policy(level), "block")
        for level in (11, 12, 20, 49):
            self.assertEqual(start_policy(level), "warn")
        for level in (50, 85, 100):
            self.assertEqual(start_policy(level), "ready")

    def test_charging(self):
        self.assertEqual(parse_battery({"level": "20", "scale": "100", "usb powered": "true", "status": "2", "temperature": "324"}),
                         {"level": 20, "power": "Charging", "temperature": 32.4})

    def test_external_power_not_charging(self):
        self.assertEqual(parse_battery({"level": "12", "usb powered": "true", "status": "4"})["power"], "External power connected")

    def test_invalid_reading(self):
        with self.assertRaises(ValueError):
            parse_battery({"level": "101"})

if __name__ == "__main__":
    unittest.main()
