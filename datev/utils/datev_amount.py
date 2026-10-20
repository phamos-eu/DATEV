# Copyright (c) 2026, phamos GmbH and contributors
# For license information, please see license.txt

"""Amount handling for the DATEV Buchungsstapel.

Inside the export pipeline every Umsatz is a plain two-decimal ``Decimal`` (see
``quantize_amount``). Only the CSV writer turns it into DATEV notation (``100,00``)
with ``DatevAmount``. Keeping the comma out of the pipeline matters: helpers call
``Decimal(str(value))`` on Umsatz, and the report preview needs real numbers.
"""

from decimal import ROUND_HALF_UP, Decimal, InvalidOperation


CENT = Decimal("0.01")


def quantize_amount(value):
	"""Return ``value`` as a ``Decimal`` rounded half-up to two decimals.

	Accepts ``Decimal``, ``int``, ``float`` and ``str``. Strings may use German
	(``1.234,56``) or English (``1,234.56``) notation: whichever separator comes last
	is the decimal separator. A string with only dots (``1.234``) is read as English notation,
	so it is 1.23, not 1234.00; mapped amounts normally come from number fields, not text.
	Returns ``None`` for ``None``, ``NaN`` or a blank string, so an empty mapped value stays
	empty instead of becoming ``0.00``.

	Raises ``ValueError`` for text that is not a number, so a wrong mapping fails
	loudly instead of exporting a wrong amount.
	"""
	# NaN is how pandas marks a missing cell; treat it like an empty value
	if value is None or (isinstance(value, float) and value != value):
		return None

	if isinstance(value, str):
		text = value.strip().replace(" ", "")
		if not text:
			return None
		if "," in text and text.rfind(",") > text.rfind("."):
			# German notation: dots are thousands separators, the comma is decimal
			text = text.replace(".", "").replace(",", ".")
		else:
			text = text.replace(",", "")
		value = text

	try:
		# str() first so a float such as 0.1 is taken as written, not as 0.1000000000000000055
		return Decimal(str(value)).quantize(CENT, rounding=ROUND_HALF_UP)
	except InvalidOperation:
		raise ValueError(f"Not a valid amount: {value!r}") from None


class DatevAmount(Decimal):
	"""Amount that renders in DATEV notation: two decimals, decimal comma, no thousands separator.

	It stays a ``Decimal`` so ``csv.QUOTE_NONNUMERIC`` writes it without quotes, as DATEV
	expects for field 1 (``^(?!0{1,10}\\,00)\\d{1,10}\\,\\d{2}$``). Use it in the CSV writer only.
	"""

	def __str__(self):
		return f"{Decimal(self):.2f}".replace(".", ",")

	__repr__ = __str__


def to_datev_amount(value):
	"""Return ``value`` as ``DatevAmount`` for the CSV, or ``None`` when it is empty."""
	amount = quantize_amount(value)
	if amount is None:
		return None
	return DatevAmount(amount)


def is_zero_amount(value):
	"""True when ``value`` is a number that rounds to 0.00. Empty values are not zero."""
	try:
		amount = quantize_amount(value)
	except ValueError:
		return False
	return amount is not None and amount == 0
