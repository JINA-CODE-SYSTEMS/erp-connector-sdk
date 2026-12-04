"""Every company name, tax number, email and address the tests and examples use, and what each stands for.

All of them are made up. None belongs to a real business or person. A fixture that
needs another one adds it here, made up, in the same shape as the real thing it stands
for (a tax number keeps its length; an address keeps the shape of an address).
``tests/test_release_hygiene.py::test_fixtures_hold_only_made_up_data`` fails on any
value of these kinds that is not on this list, and on any entry here no file uses.
"""

from __future__ import annotations

COMPANY_NAMES: dict[str, str] = {
    "Northwind Traders": "a customer and a supplier in the whole-books examples (a well-known fictional company)",
    "Example Supplies BV": "a vendor the bill-writer examples find in the ERP",
    "Example Customer Ltd": "the buyer of the README connector's invoice",
    "Acme": "a party and a connector name in the port and manifest examples",
    "X": "a customer whose name does not matter to the case",
}

TAX_NUMBERS: dict[str, str] = {
    "100200300400003": "a 15-digit tax registration number",
    "XX000000001": "the README invoice's customer tax number: a two-letter prefix, nine digits",
    "NL1": "a vendor's tax id, deliberately too short to be anyone's",
    "123": "a party's tax id, deliberately too short to be anyone's",
}

#: Long numbers that are not tax numbers, listed so that a digit string of a tax number's
#: length is never waved through unexamined.
OTHER_NUMBERS: dict[str, str] = {
    "0001112223334": "an item barcode, 13 digits",
    "2000000001234": "the id of a custom field an ERP holds a status in",
    "000111222333": "a supplier's bank account number in the purchase-side examples, 12 digits",
    "000000001": "the routing code beside that account, nine digits",
}

EMAILS: dict[str, str] = {
    "ap@example.test": "a customer's accounts-payable contact (a reserved test domain)",
    "billing@customer.example": "the README invoice's customer (a reserved example domain)",
    "secret@erp.example.test": "a password before a host in a URL the outbound rules refuse (a reserved test domain)",
    "user@erp.example.test": "a user name before a host the outbound rules refuse (a reserved test domain)",
}

ADDRESSES: dict[str, str] = {
    "12 Harbour Road": "a street line",
    "Unit 4": "a second address line",
    "Port": "a city",
    "00100": "a postal code",
    "1 Example Street": "a street line",
    "Rear building": "a third address line",
    "Exampletown": "a city",
    "9999 ZZ": "a postal code",
}

ALL: dict[str, str] = {**COMPANY_NAMES, **TAX_NUMBERS, **OTHER_NUMBERS, **EMAILS, **ADDRESSES}
