"""Build the ERPNext chart-of-accounts JSON for SKR42 from the parsed PDF rows.

Usage: python -I build_skr42.py skr42.csv out.json

Structure (mirrors ERPNext's de_kontenplan_SKR04.json):
- Bilanz roots "Aktiva", "Passiva - Eigenkapital", "Passiva - Verbindlichkeiten" with the HGB § 266
  levels (A/B/C, I/II/III) and the Bilanzposten of the DATEV PDF as the lowest group level.
- One root per GuV-Posten of the PDF (root_type Income/Expense), plus two roots for the
  Ergebnisverwendung accounts 77xx. A few curated "(Gruppe)" sub-groups in the SKR04 style.
- account_type / tax_rate follow ERPNext's SKR04 chart (see ACCOUNT_TYPES).
- Class 9 is left out except the Saldenvortrag accounts 9000-9009 (account_type Temporary).
- Accounts DATEV marks for deletion next year (footnotes 11 and 12) are left out.
"""

import csv
import json
import re
import sys
from collections import Counter, OrderedDict


MAX_NAME = 120  # "NNNN - <name> - <abbr>" must stay below Frappe's 140-character name limit

TYPO_FIXES = {
	"ausanderen": "aus anderen",
	"Kleinunternehmernach": "Kleinunternehmer nach",
	"Vereine/ Stiftungen": "Vereine/Stiftungen",
	"gGmbH/ Stiftungen": "gGmbH/Stiftungen",
	"(Vereine/Stiftungen)/ andere": "(Vereine/Stiftungen) / andere",
	"(gGmbH)/ sonstigen": "(gGmbH) / sonstigen",
	"Eigenkapital- Charakter": "Eigenkapitalcharakter",
	"herrschen- den": "herrschenden",
	"Sachspen- den": "Sachspenden",
	"Umlaufvermögens außer Vorräte)": "Umlaufvermögens (außer Vorräte)",
	"EU- Land": "EU-Land",
	"EU- Lieferungen": "EU-Lieferungen",
	"GmbH- Gesellschafter": "GmbH-Gesellschafter",
	"Gesellschafter- Geschäftsführer": "Gesellschafter-Geschäftsführer",
	"Umsatzsteuer- Vorauszahlungen": "Umsatzsteuer-Vorauszahlungen",
	"Umsatzsteuer- Identifikationsnummer": "Umsatzsteuer-Identifikationsnummer",
	"Kap- ESt": "KapESt",
}
ABBREVIATIONS = [
	("Vermögensgegenständen", "VG"),
	("Vermögensgegenstände", "VG"),
	("Verbindlichkeiten", "Verb."),
	("Anzahlungen", "Anz."),
	(" für ", " f. "),
	("verbundenen", "verb."),
	("verbundene", "verb."),
	("Beteiligungsverhältnis", "Beteiligungsverh."),
	("innergemeinschaftlichen", "innergem."),
	("innergemeinschaftlichem", "innergem."),
	("innergemeinschaftlicher", "innergem."),
	("innergemeinschaftliche", "innergem."),
	("Leistungsempfänger", "Leistungsempf."),
	("steuerpflichtigen", "steuerpfl."),
	("steuerpflichtigem", "steuerpfl."),
	("steuerpflichtig", "steuerpfl."),
	("Umsatzsteuer-Identifikationsnummer", "USt-IdNr."),
	("Umsatzsteuer", "USt"),
	("Umsatzst.", "USt"),
	("Aufwendungen", "Aufw."),
	("Rückstellungen", "Rückst."),
	("Verpflichtungen", "Verpflicht."),
	("Unternehmen", "Untern."),
	("Gesellschaftern", "Ges."),
	("Gesellschaften", "Ges."),
	("Gesellschaft", "Ges."),
	("vorangegangenen", "vorangeg."),
	("Wirtschaftsjahren", "WJ"),
	("Wirtschaftsjahr", "WJ"),
	("außerbilanziell", "außerbil."),
	("Investitionsabzugsbetrag", "IAB"),
	("Abschreibungen", "Abschr."),
	("Zinsaufwendungen", "Zinsaufw."),
	("Pensionsrückstellungen", "Pensionsrückst."),
	("vergleichbaren", "vergl."),
	("handelsrechtliches", "handelsr."),
	("Rückgängigmachung", "Rückgängigm."),
	("Kapitalgesellschaften", "Kap.-Ges."),
	("Gegenständen", "Gegenst."),
	(" und ", " u. "),
	("Leistungen", "Leist."),
	("Lieferungen", "Lief."),
	("gegenüber", "ggü."),
	("(soweit unüblich hoch)", "(unüblich hoch)"),
	("Zuwendungen, Spenden", "Spenden"),
	("in das zu erhaltende Vermögen (Vermögensstock)", "in den Vermögensstock"),
	("Tablet-Computern, Spielekonsolen u. integrierten Schaltkreisen", "Tablets, Konsolen u. Schaltkreisen"),
	("als letzter Abnehmer innerhalb Dreiecksgeschäft", "als letzter Abnehmer im Dreiecksgeschäft"),
	("geschuldet wird", "geschuldet"),
	("nicht mehr zu erwarten ist", "nicht mehr erwartet"),
	("(Passivausweis, vom gezeichneten Kapital offen abgesetzt)", "(Passivausweis)"),
	(
		"Rückst. f. mit der Altersversorgung vergleichbare langfristige Verpflicht.",
		"Rückst. f. altersversorgungsähnliche Verpflicht.",
	),
	("zur Saldierung mit VG zum langfristigen Verbleib", "zur Saldierung mit langfristigen VG"),
	("i. V. m. § 8b Abs. 3 S. 3 KStG", "i.V.m. § 8b Abs. 3 S. 3 KStG"),
	("Verluste aus dem Abgang von Gegenst. des Umlaufvermögens", "Verluste aus Abgang von UV-Gegenst."),
	("gewerbliche", "gewerbl."),
	("ähnliche", "ähnl."),
	("an solchen Rechten u. Werten", "an solchen Rechten/Werten"),
	("Pensionsrückst. u. ähnl. / vergl. Verpflicht.", "Pensionsrückst. u. ähnl. Verpflicht."),
	("Rentenverpflichtungen", "Rentenverpflicht."),
	("Erlöse aus Verkäufen Finanzanlagen", "Erlöse Verkäufe Finanzanlagen"),
	("Anlagenabgänge Finanzanlagen", "Anlagenabgänge Finanzanl."),
]
STRIP_CLAUSES = [
	r";\s*eingeforderte ausstehende Einlagen s\. Konto \d{4}",
	r"\s*\(Forderungen, nicht eingeforderte ausstehende Einlagen s\. Konto \d{4}\)",
]
ASSET_WORDS = (
	"Forderungen",
	"Sonstige Vermögensgegenstände",
	"Kassenbestand",
	"Aktiver Unterschiedsbetrag",
	"Eingeforderte",
	"Geleistete Anzahlungen",
	"Sonstige Wertpapiere",
)
LIAB_WORDS = (
	"Verbindlichkeiten",
	"Sonstige Verbindlichkeiten",
	"Rückstellungen",
	"Steuerrückstellungen",
	"Sonstige Rückstellungen",
	"Erhaltene Anzahlungen",
	"Passive latente",
)
INCOME_WORDS = ("Erträge", "Ertrag", "Sonstige Zinsen", "Auf Grund einer Gewinngemeinschaft")
ENTNAHMEN = (
	"Entnahme",
	"Ertrag aus Kapitalherabsetzung",
	"Verminderung des nutzungsgebundenen",
	"Ergebnisvorträge aus dem Vorjahr oder Gewinnvortrag",
)
EINSTELLUNGEN = (
	"Einstellung",
	"Erhöhung des nutzungsgebundenen",
	"Steuerliches Mehr-/Minderergebnis",
	"Ergebnisvorträge aus dem Vorjahr (Vereine",
	"Ausschüttung",
)
ODER = re.compile(r"(?<!-) oder (?=[A-ZÄÖÜ])")  # "A oder B" alternatives, not "Gewinn- oder Teilgewinn..."

AKTIVA_RANGES = [
	("0100", "0199", "A - Anlagevermögen", "I - Immaterielle Vermögensgegenstände"),
	("0200", "0799", "A - Anlagevermögen", "II - Sachanlagen"),
	("0800", "0999", "A - Anlagevermögen", "III - Finanzanlagen"),
	("1000", "1199", "B - Umlaufvermögen", "I - Vorräte"),
	("1200", "1499", "B - Umlaufvermögen", "II - Forderungen und sonstige Vermögensgegenstände"),
	("1500", "1549", "B - Umlaufvermögen", "III - Wertpapiere"),
	(
		"1550",
		"1899",
		"B - Umlaufvermögen",
		"IV - Kassenbestand, Bundesbankguthaben, Guthaben bei Kreditinstituten und Schecks",
	),
	("1900", "1949", "C - Rechnungsabgrenzungsposten", None),
	("1950", "1959", "D - Aktive latente Steuern", None),
	("1960", "1999", "E - Aktiver Unterschiedsbetrag aus der Vermögensverrechnung", None),
	("9000", "9009", "Vortragskonten", None),
]
FK_RANGES = [
	("3000", "3099", "B - Rückstellungen"),
	("3100", "3899", "C - Verbindlichkeiten"),
	("3900", "3999", "D - Rechnungsabgrenzungsposten"),
]
VORTRAGSKONTEN = {"9000", "9008", "9009"}
# curated sub-groups in the SKR04 style: (parent name startswith, group name, account_type, number range, name regex)
SUBGROUPS = [
	("IV - Kassenbestand", "Kasse (Gruppe)", "Cash", ("1600", "1699"), r"[Kk]asse"),
	("IV - Kassenbestand", "Bank (Gruppe)", "Bank", ("1700", "1879"), r"^Bank"),
	("Sonstige Vermögensgegenstände", "Abziehbare Vorsteuer (Gruppe)", "Tax", ("1400", "1499"), r"Vorsteuer"),
	("Sonstige Verbindlichkeiten", "Umsatzsteuer (Gruppe)", "Tax", ("3800", "3899"), r"Umsatzsteuer|USt"),
	("Umsatzerlöse", "Steuerfreie Umsätze (Gruppe)", None, ("4100", "4199"), r"[Ss]teuerfrei"),
	("Umsatzerlöse", "Erlösschmälerungen (Gruppe)", None, ("4700", "4729"), r"^Erlösschmälerungen"),
	("Umsatzerlöse", "Gewährte Skonti (Gruppe)", None, ("4730", "4749"), r"^Gewährte Skonti"),
	(
		"Umsatzerlöse",
		"Gewährte Boni und Rabatte (Gruppe)",
		None,
		("4750", "4799"),
		r"^Gewährte (Boni|Rabatte)",
	),
	("Umsatzerlöse", "Grundstückserträge (Gruppe)", None, ("4860", "4869"), r"."),
	(
		"Sonstige betriebliche Erträge",
		"Unentgeltliche Wertabgaben (Gruppe)",
		None,
		("4600", "4689"),
		r"^Unentgeltliche",
	),
	(
		"Sonstige betriebliche Erträge",
		"Erlöse aus Verkäufen und Anlagenabgänge (Gruppe)",
		None,
		("4844", "4858"),
		r"^(Erlöse aus Verkäufen|Anlagenabgänge)",
	),
	(
		"Sonstige betriebliche Erträge",
		"Erträge aus Zuschreibungen (Gruppe)",
		None,
		("4910", "4919"),
		r"^Erträge aus Zuschreibungen",
	),
	(
		"Sonstige betriebliche Erträge",
		"Verrechnete sonstige Sachbezüge (Gruppe)",
		None,
		("4940", "4949"),
		r"Sachbezüge",
	),
	(
		"Aufwendungen für Roh-",
		"Einkauf Roh-, Hilfs- und Betriebsstoffe (Gruppe)",
		None,
		("5100", "5199"),
		r"^Einkauf Roh-",
	),
	("Aufwendungen für Roh-", "Wareneingang (Gruppe)", None, ("5200", "5399"), r"^Wareneingang"),
	(
		"Aufwendungen für Roh-",
		"Innergemeinschaftlicher Erwerb (Gruppe)",
		None,
		("5400", "5499"),
		r"^Innergemeinschaftlicher Erwerb",
	),
	("Aufwendungen für Roh-", "Nachlässe (Gruppe)", None, ("5700", "5729"), r"^Nachlässe"),
	("Aufwendungen für Roh-", "Erhaltene Skonti (Gruppe)", None, ("5730", "5799"), r"^Erhaltene Skonti"),
	(
		"Aufwendungen für Roh-",
		"Bezugsnebenkosten (Gruppe)",
		None,
		("5800", "5899"),
		r"^(Bezugsnebenkosten|Leergut|Zölle|Verpackungsmaterial)",
	),
	(
		"Aufwendungen für bezogene Leistungen",
		"Erhaltene Skonti aus bezogenen Leistungen (Gruppe)",
		None,
		("5950", "5959"),
		r"^Erhaltene Skonti",
	),
	("Sonstige betriebliche Aufwendungen", "Raumkosten (Gruppe)", None, ("6309", "6359"), r"."),
	(
		"Sonstige betriebliche Aufwendungen",
		"Zuwendungen und Spenden (Gruppe)",
		None,
		("6390", "6399"),
		r"Zuwendung|Spende",
	),
	(
		"Sonstige betriebliche Aufwendungen",
		"Versicherungen, Beiträge und Abgaben (Gruppe)",
		None,
		("6400", "6449"),
		r".",
	),
	(
		"Sonstige betriebliche Aufwendungen",
		"Reparaturen und Instandhaltung (Gruppe)",
		None,
		("6450", "6499"),
		r".",
	),
	("Sonstige betriebliche Aufwendungen", "Fahrzeugkosten (Gruppe)", None, ("6500", "6599"), r"."),
	("Sonstige betriebliche Aufwendungen", "Werbe- und Reisekosten (Gruppe)", None, ("6600", "6699"), r"."),
	("Sonstige betriebliche Aufwendungen", "Kosten der Warenabgabe (Gruppe)", None, ("6700", "6799"), r"."),
	(
		"Sonstige betriebliche Aufwendungen",
		"Verschiedene betriebliche Kosten (Gruppe)",
		None,
		("6800", "6899"),
		r".",
	),
]
# account_type per account, following ERPNext's SKR04 chart. ERPNext picks the Company defaults
# (default receivable/payable/cash/bank/depreciation account) from the LAST created account of a type,
# so only the account that should become the default carries these types; the groups are typed too,
# so accounts added later under them inherit the type in the tree view.
ACCOUNT_TYPES = {
	"0143": "Fixed Asset",
	"0200": "Fixed Asset",
	"0400": "Fixed Asset",
	"0500": "Fixed Asset",
	"0700": "Capital Work in Progress",
	"1000": "Stock",
	"1040": "Stock",
	"1100": "Stock",
	"1200": "Receivable",
	"1600": "Cash",
	"1800": "Bank",
	"1950": "Tax",
	"2500": "Equity",
	"2900": "Equity",
	"3300": "Payable",
	"4200": "Income Account",
	"4300": "Income Account",
	"4340": "Income Account",
	"4400": "Income Account",
	"5000": "Expense Account",
	"5100": "Expense Account",
	"5900": "Expense Account",
	"6000": "Expense Account",
	"6100": "Expense Account",
	"6110": "Expense Account",
	"6120": "Expense Account",
	"6220": "Depreciation",
	"6990": "Cost of Goods Sold",
	"6992": "Expenses Included In Valuation",
	"7000": "Income Account",
	"7010": "Income Account",
	"7100": "Income Account",
	"7119": "Income Account",
	"7600": "Tax",
	"7610": "Tax",
	"9000": "Temporary",
	"9008": "Temporary",
	"9009": "Temporary",
}
TAX_RATES = {"1401": 7.0, "1406": 19.0, "1426": 19.0, "3801": 7.0, "3806": 19.0, "3856": 19.0}
GROUP_TYPES = {
	"A - Anlagevermögen": "Fixed Asset",
	"Forderungen aus Lieferungen und Leistungen": "Receivable",
	"C - Verbindlichkeiten": "Payable",
	"Verbindlichkeiten aus Lieferungen und Leistungen": "Payable",
	"Sonstige Verbindlichkeiten": "Payable",
	"A - Eigenkapital": "Equity",
}
INHERITED_TYPES = ("Tax",)
RENAMES = {  # same name twice in one Bilanzposten: say which building the account belongs to
	"0305": "Garagen (Wohnbauten)",
	"0310": "Außenanlagen (Wohnbauten)",
	"0315": "Hof- und Wegebefestigungen (Wohnbauten)",
	"0340": "Geschäftsbauten (auf fremden Grundstücken)",
	"0350": "Fabrikbauten (auf fremden Grundstücken)",
	"0360": "Wohnbauten (auf fremden Grundstücken)",
	"0370": "Andere Bauten (auf fremden Grundstücken)",
	"0380": "Garagen (auf fremden Grundstücken)",
	"0390": "Außenanlagen (auf fremden Grundstücken)",
	"0395": "Hof- und Wegebefestigungen (auf fremden Grundstücken)",
}
DELETED_NEXT_YEAR = {"11", "12"}
# Names the PDF parser gets wrong; applied before "- Restlaufzeit ..." rows take over the name of
# the account above them (GitLab #91). In the PDF the first line of 3420's name sits above its
# number, so the parser gave it to 3403.
NAME_FIXES = {
	"3403": "- Restlaufzeit größer 5 Jahre",
	"3420": "Verbindlichkeiten aus Lieferungen und Leistungen gegenüber verbundenen Unternehmen",
}
OVERRIDES = {  # names that stay too long after the generic abbreviations, shortened by hand in the SKR04 style
	"0100": "Entgeltlich erworbene Konzessionen, gewerbl. Schutzrechte u. ähnl. Rechte u. Werte sowie Lizenzen an solchen",
	"4335": "Erlöse aus Lief. von Mobilfunkgeräten etc., f. die der Leistungsempf. die USt nach § 13b UStG schuldet",
	"4738": "Gewährte Skonti a. Lief. v. Mobilfunkgeräten etc., f. die der Leistungsempf. die USt schuldet (§ 13b UStG)",
	"4742": "Gewährte Skonti aus Erlösen aus im anderen EU-Land steuerpfl. sonst. Leist., f. die der Leistungsempf. die USt schuldet",
	"5792": "Erhaltene Skonti aus Erwerb Roh-, Hilfs- u. Betriebsstoffe als letzter Abnehmer im Dreiecksgeschäft 19 % VSt u. 19 % USt",
	"5954": "Erhaltene Skonti aus Leist. § 13b UStG (Leistungsempf. schuldet die Steuer), ohne Vorsteuer, mit 19 % USt",
	"6290": "Abschr. auf Forderungen ggü. Kap.-Ges. mit Beteiligung (unüblich hoch), § 3c EStG bzw. § 8b Abs. 3 KStG",
	"6898": "Anlagenabgänge Finanzanl. § 3 Nr. 40 EStG bzw. § 8b Abs. 2 i.V.m. Abs. 3 S. 3 KStG (Restbuchwert bei Buchverlust)",
	"7745": "Entnahmen aus anderen Gewinnrücklagen (gGmbH) / Verminderung des Vereins-/Stiftungskapitals aus Vermögensumschichtungen",
	"7747": "Entnahme aus Vereinskapital / sonst. nicht zeitnah zu verwendenden Mitteln (Stiftungen) / Kapitalrücklage (gGmbH)",
	"7775": "Einstellung in andere Gewinnrücklagen (gGmbH) / Erhöhung des Vereins-/Stiftungskapitals aus Vermögensumschichtungen",
	"7777": "Einstellung in Vereinskapital / sonst. nicht zeitnah zu verwendende Mittel (Stiftung) / Kapitalrücklage (gGmbH)",
}
POSTEN_OVERRIDES = {
	"Entgeltlich erworbene Konzessionen, gewerbliche Schutzrechte und ähnliche Rechte und Werte sowie Lizenzen an solchen Rechten und Werten": "Entgeltlich erworbene Konzessionen, gewerbl. Schutzrechte u. ähnl. Rechte u. Werte sowie Lizenzen an solchen",
}


def fix_text(s):
	for a, b in TYPO_FIXES.items():
		s = s.replace(a, b)
	for rx in STRIP_CLAUSES:
		s = re.sub(rx, "", s)
	return re.sub(r"\s+", " ", s).strip()


def shorten(s, log=None):
	for a, b in ABBREVIATIONS:
		if len(s) <= MAX_NAME:
			break
		s = s.replace(a, b)
	if len(s) > MAX_NAME:
		cut = s[: MAX_NAME - 1].rsplit(" ", 1)[0] + "…"
		if log is not None:
			log.append(f"truncated: {s!r} -> {cut!r}")
		s = cut
	return s


def short_label(s):
	return re.sub(r"^([A-Z]|[IVX]+) - ", "", s)


def norm(s):
	return re.sub(r"[^a-z0-9äöüß]", "", s.lower())


def pick_side(posten, side):
	"""'A oder B' labels name the Bilanz position for debit and credit balances; keep the one matching the root."""
	alts = [a.strip() for a in ODER.split(posten)]
	if len(alts) > 1:
		other = LIAB_WORDS if side == "asset" else ASSET_WORDS
		posten = next((a for a in alts if not a.startswith(other)), alts[0])
	if side == "asset" and posten.startswith(LIAB_WORDS):
		return ""  # a liability position inside the Aktiva classes: no Posten level
	if side == "liability" and posten.startswith(ASSET_WORDS):
		return "Sonstige Verbindlichkeiten"
	return posten


def prepare(rows, log):
	"""Clean names, pick the Bilanz/GuV-Posten per account and drop what the chart leaves out."""
	out = []
	main_name = None
	for r in rows:
		n, k = r["number"], r["klasse"]
		if set(r["footnotes"].split()) & DELETED_NEXT_YEAR:
			log.append(f"left out (deleted by DATEV next year): {n} {r['name']}")
			continue
		if k == "9" and n not in VORTRAGSKONTEN:
			continue  # statistical accounts
		name = fix_text(r["name"])
		if n in NAME_FIXES:
			name = NAME_FIXES[n]
		if name.startswith("- "):
			name = (
				f"{main_name} {name}"  # "- Restlaufzeit bis 1 Jahr" belongs to the account listed before it
			)
		else:
			main_name = re.sub(r"\s+- Restlaufzeit.*$", "", name)
		name = RENAMES.get(n) or OVERRIDES.get(n) or shorten(name, log)
		posten = fix_text(r["posten"])
		posten = POSTEN_OVERRIDES.get(posten, posten)
		if k in ("0", "1") or k == "9":
			posten = pick_side(posten, "asset")
			if "1400" <= n <= "1499" and "Vorsteuer" in name:
				posten = "Sonstige Vermögensgegenstände"
		elif k == "3":
			posten = pick_side(posten, "liability")
			if "3800" <= n <= "3899" and re.search(r"Umsatzsteuer|USt", name):
				posten = "Sonstige Verbindlichkeiten"
		elif k == "4" and posten.startswith("Erhöhung oder Verminderung des Bestand"):
			posten = "Erhöhung oder Verminderung des Bestands an fertigen und unfertigen Erzeugnissen und Leistungen"
		elif k == "7" and not posten.startswith(ENTNAHMEN + EINSTELLUNGEN):
			posten = re.split(r"(?<!-) oder ", posten)[0].strip()
			posten = posten[0].upper() + posten[1:]
		if not (k == "7" and posten.startswith(ENTNAHMEN + EINSTELLUNGEN)):
			posten = shorten(posten, log)  # Ergebnisverwendung labels are only used for routing
		out.append({**r, "name": name, "posten": posten})
	return out


class Chart:
	def __init__(self):
		self.tree = OrderedDict()
		self.paths = {}
		self.log = []

	def group(self, parent, name, **meta):
		if name not in parent:
			parent[name] = OrderedDict(meta)
			self.paths[id(parent[name])] = [*self.paths.get(id(parent), []), name]
		return parent[name]

	def path(self, node):
		return self.paths.get(id(node), [])

	def parent_for(self, r, posten_count):
		n, k, posten = r["number"], r["klasse"], r["posten"]
		t = self.tree
		if k in ("0", "1", "9"):
			root = self.group(t, "Aktiva", root_type="Asset")
			lo_hi = next(((l1, l2) for lo, hi, l1, l2 in AKTIVA_RANGES if lo <= n <= hi), None)
			if not lo_hi:
				return None
			l1, l2 = lo_hi
			if posten.startswith("Aktiver Unterschiedsbetrag"):
				l1, l2 = "E - Aktiver Unterschiedsbetrag aus der Vermögensverrechnung", None
			if r["name"].startswith("Aktive latente Steuern"):
				l1, l2 = "D - Aktive latente Steuern", None
			g = self.group(root, l1)
			g = self.group(g, l2) if l2 else g
		elif k == "2":
			root = self.group(t, "Passiva - Eigenkapital", root_type="Equity")
			l1 = (
				"B - Sonderposten"
				if "Sonderposten" in posten
				else "C - Noch nicht verwendete Spenden"
				if "Spenden" in posten
				else "A - Eigenkapital"
			)
			g = self.group(root, l1)
		elif k == "3":
			root = self.group(t, "Passiva - Verbindlichkeiten", root_type="Liability")
			l1 = next((l1 for lo, hi, l1 in FK_RANGES if lo <= n <= hi), None)
			if r["name"].startswith("Passive latente Steuern"):
				l1 = "E - Passive latente Steuern"
			g = self.group(root, l1)
		elif k == "4":
			return self.group(t, posten, root_type="Income")
		elif k in ("5", "6"):
			return self.group(t, posten, root_type="Expense")
		elif k == "7":
			if posten.startswith(ENTNAHMEN):
				return self.group(
					t, "Ergebnisverwendung - Entnahmen aus Rücklagen und Kapital", root_type="Income"
				)
			if posten.startswith(EINSTELLUNGEN):
				return self.group(
					t, "Ergebnisverwendung - Einstellungen in Rücklagen und Kapital", root_type="Expense"
				)
			return self.group(t, posten, root_type="Income" if posten.startswith(INCOME_WORDS) else "Expense")
		else:
			return None
		# the Posten repeats the level above it, or names a single account -> no extra level
		above = {norm(short_label(p)) for p in self.path(g)}
		if (
			not posten
			or norm(posten) in above
			or (norm(posten) == norm(r["name"]) and posten_count[(k, posten)] == 1)
		):
			return g
		return self.group(g, posten)

	def build(self, rows):
		posten_count = Counter((r["klasse"], r["posten"]) for r in rows)
		for r in rows:
			parent = self.parent_for(r, posten_count)
			if parent is None:
				self.log.append(f"no place: {r['number']} {r['name']}")
				continue
			pname = self.path(parent)[-1]
			for prefix, gname, gtype, (lo, hi), rx in SUBGROUPS:
				if pname.startswith(prefix) and lo <= r["number"] <= hi and re.search(rx, r["name"]):
					parent = self.group(parent, gname, **({"account_type": gtype} if gtype else {}))
					break
			meta = OrderedDict(account_number=r["number"])
			account_type = ACCOUNT_TYPES.get(r["number"])
			if not account_type and parent.get("account_type") in INHERITED_TYPES:
				account_type = parent["account_type"]
			if account_type:
				meta["account_type"] = account_type
			if r["number"] in TAX_RATES:
				meta["tax_rate"] = TAX_RATES[r["number"]]
			name = r["name"]
			if name in parent:
				self.log.append(f"duplicate name in {pname}: {r['number']} {name}")
				name = f"{name} ({r['number']})"
			parent[name] = meta
		self.type_groups()
		self.dedupe_groups()

	def type_groups(self):
		for gname, gtype in GROUP_TYPES.items():
			for g in self.find_groups(self.tree, gname):
				g["account_type"] = gtype
		for g in self.find_groups(self.tree, "A - Eigenkapital"):
			for v in g.values():
				if isinstance(v, dict) and not v.get("account_number"):
					v["account_type"] = "Equity"

	def find_groups(self, n, name, found=None):
		found = [] if found is None else found
		for k, v in n.items():
			if isinstance(v, dict):
				if k == name and not v.get("account_number"):
					found.append(v)
				self.find_groups(v, name, found)
		return found

	def dedupe_groups(self):
		"""ERPNext names groups "<name> - <abbr>", so group names must be unique in the whole chart."""
		seen = Counter()

		def walk(n):
			for k in list(n.keys()):
				v = n[k]
				if isinstance(v, dict):
					if not v.get("account_number"):
						seen[k] += 1
						if seen[k] > 1:
							new = f"{k} ({short_label(self.path(n)[-1])})"
							self.log.append(f"renamed group {k!r} -> {new!r}")
							n[new] = n.pop(k)
					walk(v)

		walk(self.tree)


def first_number(n):
	"""Smallest account number in the subtree, used to keep the DATEV order in the file."""
	own = [n["account_number"]] if n.get("account_number") else []
	return min(own + [first_number(v) for v in n.values() if isinstance(v, dict)] or ["9999"])


def finalize(n, root=False):
	"""Order metadata before children, mark groups, and sort children in account-number order."""
	out = OrderedDict()
	for k in ("root_type", "account_type", "is_group", "account_number", "tax_rate"):
		if k in n:
			out[k] = n[k]
	children = [(k, v) for k, v in n.items() if isinstance(v, dict)]
	if children and not root:
		out["is_group"] = 1
	children.sort(key=lambda kv: (first_number(kv[1]), kv[0]))
	for k, v in children:
		out[k] = finalize(v)
	return out


if __name__ == "__main__":
	log = []
	rows = prepare(list(csv.DictReader(open(sys.argv[1], encoding="utf-8"))), log)
	chart = Chart()
	chart.log = log
	chart.build(rows)
	with open(sys.argv[2], "w", encoding="utf-8") as f:
		json.dump(
			OrderedDict(
				country_code="de", name="SKR42 mit Kontonummern", tree=finalize(chart.tree, root=True)
			),
			f,
			indent=4,
		)
		f.write("\n")
	for line in log:
		print(line, file=sys.stderr)
