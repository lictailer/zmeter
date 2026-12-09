"""Address matching, dropdown choices and the default-address rule
(zcore/device_config.py, ADR 005 decision 4 as amended 2026-12-09).

Qt-free and hardware-free: Search results are plain FoundAddress values.
"""

import unittest

from zcore.device_config import (
    DriverInfo,
    FoundAddress,
    KnownAddress,
    address_choices,
    address_matches,
    default_address,
    is_address_pattern,
    normalize_address,
)

SP150 = DriverInfo("sp150", address_kind="visa")
SR860 = DriverInfo("sr860", address_kind="visa")
ARDUINO = DriverInfo("arduino_steppers", address_kind="com_port")
K10CR1 = DriverInfo("k10cr1", address_kind="kinesis_serial", search_filter="55")
BBD30X = DriverInfo("bbd30x", address_kind="kinesis_serial", search_filter="103")
NI6423 = DriverInfo("ni6423", address_kind="ni_device", search_filter="6423")
NIDAQ = DriverInfo("nidaq", address_kind="ni_device")
FOUR9 = DriverInfo("four9", address_kind="vendor")
MOCK = DriverInfo("mock_device", address_kind="none")

SP150_KNOWN = (KnownAddress("GPIB*::11::INSTR", "SP-150 factory address"),)


def visa(*addresses):
    return tuple(FoundAddress("visa", address) for address in addresses)


class MatchingTests(unittest.TestCase):
    def test_pattern_matches_any_gpib_board(self):
        for address in ("GPIB0::11::INSTR", "GPIB2::11::INSTR", "gpib1::11::instr", "GPIB3::11"):
            self.assertTrue(address_matches("GPIB*::11::INSTR", address, "visa"), address)
        for address in ("GPIB0::1::INSTR", "GPIB0::111::INSTR", "USB0::11::INSTR", ""):
            self.assertFalse(address_matches("GPIB*::11::INSTR", address, "visa"), address)

    def test_short_pattern_matches_with_or_without_instr(self):
        self.assertTrue(address_matches("GPIB*::11", "GPIB0::11::INSTR", "visa"))
        self.assertTrue(address_matches("GPIB0::8::INSTR", "gpib0::8", "visa"))

    def test_plain_addresses_compare_without_case(self):
        self.assertTrue(address_matches("Dev2", "dev2", "ni_device"))
        self.assertTrue(address_matches("com6", "COM6", "com_port"))
        self.assertFalse(address_matches("COM6", "COM16", "com_port"))

    def test_other_regex_characters_are_literal(self):
        self.assertFalse(address_matches("a.b", "axb"))
        self.assertTrue(address_matches("[x]*", "[x]1"))
        self.assertTrue(is_address_pattern("GPIB*::1"))
        self.assertFalse(is_address_pattern("GPIB0::1::INSTR"))
        self.assertEqual(normalize_address(" GPIB0::5::INSTR ", "visa"), "gpib0::5")


class DefaultAddressTests(unittest.TestCase):
    def test_no_default_before_a_search_for_searchable_kinds(self):
        self.assertEqual(default_address(SP150, SP150_KNOWN, None), "")
        self.assertEqual(default_address(BBD30X, (KnownAddress("103529564"),), None), "")

    def test_known_pattern_matching_one_found_address_on_another_board(self):
        found = visa("GPIB0::6::INSTR", "GPIB2::11::INSTR", "USB0::0x1::INSTR")
        self.assertEqual(default_address(SP150, SP150_KNOWN, found), "GPIB2::11::INSTR")

    def test_two_matches_give_no_default(self):
        found = visa("GPIB0::11::INSTR", "GPIB1::11::INSTR")
        self.assertEqual(default_address(SP150, SP150_KNOWN, found), "")

    def test_a_match_used_by_another_row_is_skipped(self):
        found = visa("GPIB0::11::INSTR", "GPIB1::11::INSTR")
        self.assertEqual(
            default_address(SP150, SP150_KNOWN, found, used=("gpib0::11",)), "GPIB1::11::INSTR"
        )
        self.assertEqual(default_address(SP150, SP150_KNOWN, visa("GPIB0::11::INSTR"), used=("GPIB0::11::INSTR",)), "")

    def test_known_entry_not_found_gives_no_default(self):
        self.assertEqual(default_address(SP150, SP150_KNOWN, visa("GPIB0::6::INSTR")), "")
        known = (KnownAddress("103529564", "stage"),)
        self.assertEqual(default_address(BBD30X, known, (FoundAddress("kinesis_serial", "55000001"),)), "")

    def test_visa_without_known_entry_is_never_guessed(self):
        self.assertEqual(default_address(SR860, (), visa("GPIB0::6::INSTR")), "")
        com = (FoundAddress("com_port", "COM6", "Arduino Uno"),)
        self.assertEqual(default_address(ARDUINO, (), com), "")

    def test_com_known_entry_found_is_the_default(self):
        com = (FoundAddress("com_port", "COM6"), FoundAddress("com_port", "COM7"))
        self.assertEqual(default_address(ARDUINO, (KnownAddress("com7"),), com), "COM7")

    def test_bbd30x_known_serial_wins_over_other_bbds(self):
        found = (
            FoundAddress("kinesis_serial", "103000001"),
            FoundAddress("kinesis_serial", "103529564"),
            FoundAddress("kinesis_serial", "55000001"),
        )
        self.assertEqual(default_address(BBD30X, (KnownAddress("103529564"),), found), "103529564")

    def test_one_found_device_of_the_right_type(self):
        found = (
            FoundAddress("kinesis_serial", "103529564"),
            FoundAddress("kinesis_serial", "55123456"),
        )
        self.assertEqual(default_address(K10CR1, (), found), "55123456")
        two = found + (FoundAddress("kinesis_serial", "55999999"),)
        self.assertEqual(default_address(K10CR1, (), two), "")
        self.assertEqual(default_address(K10CR1, (), two, used=("55123456",)), "55999999")

    def test_ni_product_type(self):
        found = (
            FoundAddress("ni_device", "Dev1", product="USB-6211"),
            FoundAddress("ni_device", "Dev2", product="USB-6423"),
        )
        self.assertEqual(default_address(NI6423, (), found), "Dev2")
        # nidaq has no type filter: two NI devices, no known entry -> no default.
        self.assertEqual(default_address(NIDAQ, (), found), "")
        self.assertEqual(default_address(NIDAQ, (KnownAddress("dev1"),), found), "Dev1")

    def test_kind_without_search_uses_the_one_known_address(self):
        self.assertEqual(default_address(FOUR9, (KnownAddress("127.0.0.1:5050"),), None), "127.0.0.1:5050")
        two = (KnownAddress("a:1"), KnownAddress("b:2"))
        self.assertEqual(default_address(FOUR9, two, None), "")
        self.assertEqual(default_address(FOUR9, two, None, used=("a:1",)), "b:2")
        self.assertEqual(default_address(FOUR9, (KnownAddress("a:1"),), None, used=("A:1",)), "")
        self.assertEqual(default_address(FOUR9, (KnownAddress("host*:1"),), None), "")

    def test_no_address_kind(self):
        self.assertEqual(default_address(MOCK, (KnownAddress("x"),), visa("x")), "")


class AddressChoiceTests(unittest.TestCase):
    def test_found_first_with_known_label_then_unmatched_known(self):
        known = (KnownAddress("GPIB*::11::INSTR", "SP-150"), KnownAddress("GPIB5::3::INSTR", "spare"))
        found = (
            FoundAddress("visa", "GPIB0::6::INSTR", "GPIB instrument"),
            FoundAddress("visa", "GPIB2::11::INSTR"),
            FoundAddress("com_port", "COM3"),
        )
        choices = address_choices(SP150, known, found, used_by={"gpib0::6::instr": "sr860_0"})
        self.assertEqual(
            [(c.address, c.group, c.label, c.used_by, c.not_found) for c in choices],
            [
                ("GPIB0::6::INSTR", "found", "", "sr860_0", False),
                ("GPIB2::11::INSTR", "found", "SP-150", "", False),
                ("GPIB5::3::INSTR", "known", "spare", "", True),
            ],
        )
        self.assertIn("[used by sr860_0]", choices[0].text)
        self.assertIn("[not found]", choices[2].text)

    def test_unmatched_pattern_is_listed_but_not_selectable(self):
        choices = address_choices(SP150, SP150_KNOWN, visa("GPIB0::6::INSTR"))
        self.assertEqual(choices[-1].address, "GPIB*::11::INSTR")
        self.assertFalse(choices[-1].selectable)

    def test_before_a_search_known_entries_are_not_marked_not_found(self):
        choices = address_choices(BBD30X, (KnownAddress("103529564", "stage"),), None)
        self.assertEqual([(c.group, c.not_found) for c in choices], [("known", False)])

    def test_found_is_narrowed_to_the_device_type(self):
        found = (
            FoundAddress("kinesis_serial", "55000001"),
            FoundAddress("kinesis_serial", "103529564"),
            FoundAddress("kinesis_serial", "35995686"),
        )
        choices = address_choices(K10CR1, (KnownAddress("35995686", "to check"),), found)
        # The known serial shows even though it does not start with 55.
        self.assertEqual([(c.address, c.group) for c in choices], [("55000001", "found"), ("35995686", "found")])

    def test_vendor_kind_lists_only_known(self):
        choices = address_choices(FOUR9, (KnownAddress("127.0.0.1:5050", "four9"),), visa("x"))
        self.assertEqual([(c.address, c.group, c.not_found) for c in choices], [("127.0.0.1:5050", "known", False)])

    def test_duplicate_found_addresses_are_listed_once(self):
        choices = address_choices(SR860, (), visa("GPIB0::6::INSTR", "gpib0::6"))
        self.assertEqual(len(choices), 1)


if __name__ == "__main__":
    unittest.main()
