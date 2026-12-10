"""Offline regression tests for printer state, substate, and alert messages."""
import unittest

from pixcut.orchestrator import PixcutClient, _describe_alerts, _extract_alert_codes


class PrinterStatusMappingTests(unittest.TestCase):
    def setUp(self):
        # These display helpers do not need a transport or device connection.
        self.client = PixcutClient.__new__(PixcutClient)

    def test_printer_state_labels_match_status_meanings(self):
        expected = {
            "20": "Ready",
            "30": "Asleep",
            "40": "Busy",
            "50": "Off",
            "60": "Error",
        }
        for raw, message in expected.items():
            with self.subTest(state=raw):
                self.assertEqual(self.client._human_printer_state(raw), message)

    def test_printing_and_cutting_substates_have_friendly_labels(self):
        expected = {
            3018: "Printing Yellow",
            3019: "Printing Magenta",
            3020: "Printing Cyan",
            3021: "Printing OC",
            3028: "Cut Pick",
            3029: "Cut Home",
            3030: "Cutting",
            3031: "Cut Eject",
        }
        for raw, message in expected.items():
            with self.subTest(substate=raw):
                self.assertEqual(self.client._human_printer_sub_state(raw), message)

    def test_requested_alerts_have_specific_action_messages(self):
        expected_phrases = {
            5001: "Paper is empty",
            5306: "No paper/media cartridge installed",
            5401: "out of paper",
            5506: "cover is open",
            5417: "waiting for paper removal",
            5418: "waiting for paper removal",
            8101: "cartridge empty",
            8102: "No ink ribbon installed",
        }
        for code, phrase in expected_phrases.items():
            with self.subTest(alert=code):
                self.assertIn(phrase, _describe_alerts(f"::{code}"))

    def test_unmapped_jam_family_codes_get_guidance_and_keep_raw_code(self):
        expected_phrases = {
            5499: "Paper feed/media fault",
            8188: "Ribbon or print-media fault",
            8488: "Cutter/media fault",
        }
        for code, phrase in expected_phrases.items():
            with self.subTest(alert=code):
                message = _describe_alerts(f"::{code}")
                self.assertIn(f"Error {code}:", message)
                self.assertIn(phrase, message)

    def test_unknown_values_keep_safe_raw_fallbacks(self):
        self.assertEqual(self.client._human_printer_state("77"), "77")
        self.assertEqual(self.client._human_printer_sub_state("3999"), "3999")
        self.assertIn("Error 7777: (unknown code", _describe_alerts("::7777"))
        raw_alert = "::7777"
        _describe_alerts(raw_alert)
        self.assertEqual(raw_alert, "::7777")
        self.assertEqual(_extract_alert_codes(raw_alert), {7777})


if __name__ == "__main__":
    unittest.main()
