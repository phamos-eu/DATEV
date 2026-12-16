"""Generate the SKR04 -> SKR42 mapping shipped with the app (GitLab #91).

Usage (from the bench's sites folder):
    ../env/bin/python -I ../apps/datev/datev/datev/chart_of_accounts/tools/build_skr04_skr42_mapping.py \
        ../apps/erpnext/erpnext/accounts/doctype/account/chart_of_accounts/verified/de_kontenplan_SKR04.json \
        ../apps/datev/datev/datev/chart_of_accounts/de_kontenplan_SKR42.json \
        ../apps/datev/datev/datev/chart_of_accounts/mappings/skr04_to_skr42.json

For every numbered SKR04 ledger account it looks for the SKR42 account a bookkeeper would pick:
1. the same number, if the names agree (the two charts reuse some numbers for other things);
2. otherwise the most similar name with the same root type.
A candidate must have the same tax rate in its name ("19 %", "7 %"), the same tax side
(Vorsteuer / Umsatzsteuer) and the same root type. Accounts without a good candidate are left out;
the Chart of Accounts Switch then asks a person. The result is a proposal: every row is still
confirmed in the switch, and the Steuerberater should review it.

Writes the JSON mapping and prints the open accounts and the low-confidence matches on stderr.
"""

import difflib
import json
import re
import sys


META = {
	"account_name",
	"account_number",
	"account_type",
	"account_category",
	"root_type",
	"is_group",
	"tax_rate",
	"account_currency",
}
ABBREVIATIONS = {
	"vg": "vermögensgegenstände",
	"verb": "verbindlichkeiten",
	"anz": "anzahlungen",
	"f": "für",
	"gg": "gegenüber",
	"b": "bis",
	"j": "jahr",
	"ust": "umsatzsteuer",
	"vst": "vorsteuer",
	"innergem": "innergemeinschaftlich",
	"untern": "unternehmen",
	"aufw": "aufwendungen",
	"rückst": "rückstellungen",
	"abschr": "abschreibungen",
	"ähnl": "ähnliche",
	"gewerbl": "gewerbliche",
	"verplicht": "verpflichtungen",
	"verpflicht": "verpflichtungen",
	"kfz": "fahrzeuge",
	"sonst": "sonstige",
	"gew": "gewährte",
	"lul": "lieferungen und leistungen",
	"lief": "lieferungen",
	"leist": "leistungen",
	"ford": "forderungen",
	"unt": "unternehmen",
	"vermögensgegenst": "vermögensgegenstände",
}
# remaining terms: SKR04 in ERPNext writes "(größer 1 J.)", SKR42 "- Restlaufzeit größer 1 Jahr"
TERMS = [
	(r"\(b\. ?1 J\.\)|restlaufzeit bis ?1 jahr", "bis1"),
	(r"\((größer|mehr als) 1 J\.\)|restlaufzeit größer 1 jahr", "gt1"),
	(r"\(1-5 J\.\)|restlaufzeit 1 bis 5 jahre", "1to5"),
	(r"\(größer 5 J\.\)|restlaufzeit größer 5 jahre", "gt5"),
]
STOPWORDS = {
	"und",
	"oder",
	"aus",
	"für",
	"gegen",
	"gegenüber",
	"mit",
	"von",
	"der",
	"die",
	"das",
	"des",
	"dem",
	"den",
	"nach",
	"bei",
	"im",
	"in",
	"an",
	"auf",
	"zu",
	"zur",
	"zum",
	"ohne",
	"sowie",
	"nicht",
	"bis",
	"größer",
	"jahr",
	"jahre",
	"restlaufzeit",
}
# Decisions from the DATEV review of the generated pairs (GitLab #91, review note of 2026-12-11).
# REVIEWED: the right SKR42 account where the rules pick a wrong one. DROPPED: no proposal; a
# person decides in the switch (different provision, sphere or a question for the Steuerberater).
REVIEWED = {
	"3810": "3820",  # Umsatzsteuer nicht fällig (SKR42 3810 is USt nach § 13b)
	"3816": "3826",  # Umsatzsteuer nicht fällig 19 %
	"3820": "3840",  # Umsatzsteuer-Vorauszahlungen (SKR42 3820 is USt nicht fällig)
	"1248": "1246",  # Einzelwertberichtigungen bis 1 Jahr (SKR42 1248 is Pauschalwertberichtigung)
}
DROPPED = {
	"3850",  # Einfuhrumsatzsteuer aufgeschoben: no SKR42 equivalent in the chart file
	"1420",  # Umsatzsteuerforderungen: current year vs prior year, Steuerberater decides
	"3030",
	"7644",  # Gewerbesteuer-Rückstellung: SKR42 only has the § 4 Abs. 5b EStG accounts
	"4837",  # betriebsfremd is not betrieblich
	"4928",
	"4939",
	"6924",  # other provisions than § 6b Abs. 3 EStG
	"4136",
	"4138",  # SKR42 splits § 25 and § 25a UStG
	"7255",  # SKR42 7255 adds § 6b EStG-Rücklage
}
SAME_NUMBER_CUTOFF = 0.5
NAME_CUTOFF = 0.72
COVERAGE = 0.75


def leaves(path):
	tree = json.load(open(path, encoding="utf-8"))["tree"]
	out = {}

	def walk(node, root_type):
		for name, child in node.items():
			if name in META or not isinstance(child, dict):
				continue
			rt = child.get("root_type") or root_type
			kids = [k for k, v in child.items() if k not in META and isinstance(v, dict)]
			if kids:
				walk(child, rt)
			elif child.get("account_number"):
				out[str(child["account_number"])] = {"name": name.strip(), "root_type": rt}

	walk(tree, None)
	return out


def normalize(name):
	text = name.lower()
	# "Verb." is Verbindlichkeiten, except in "verb. Unternehmen" (verbundene)
	text = re.sub(r"\bverb\.?\s+(untern|unternehmen)\b", r"verbundene \1", text)
	words = re.sub(r"[^a-z0-9äöüß%,]+", " ", text).replace(",", " , ").split()
	return " ".join(ABBREVIATIONS.get(w, w) for w in words)


def rates(name):
	return set(re.findall(r"(\d+(?:,\d+)?)\s*%", name))


def side(name):
	n = name.lower()
	return ("vorsteuer" in n or "vst" in n.split(), "umsatzsteuer" in n or " ust" in f" {n}")


def term(name):
	for pattern, key in TERMS:
		if re.search(pattern, name, flags=re.IGNORECASE):
			return key
	return None


def words(name):
	return [w for w in normalize(name).split() if w not in STOPWORDS and not re.fullmatch(r"[\d%,§.]+", w)]


def same_number_compatible(a, b):
	"""For the same number only the hard facts must agree; the names are compared by similarity."""
	return (
		a["root_type"] == b["root_type"]
		and rates(a["name"]) == rates(b["name"])
		and side(a["name"]) == side(b["name"])
		and term(a["name"]) == term(b["name"])
	)


def compatible(a, b):
	"""Same root type, tax rate, tax side and remaining term; same first word (gewährt/erhalten,
	Erlöse/Forderungsverluste ...); and the most specific word of the source appears in the target."""
	if (
		a["root_type"] != b["root_type"]
		or rates(a["name"]) != rates(b["name"])
		or side(a["name"]) != side(b["name"])
	):
		return False
	if term(a["name"]) != term(b["name"]):
		return False
	wa, wb = words(a["name"]), words(b["name"])
	if not wa or not wb or wa[0] != wb[0]:
		return False
	# most of the meaningful words of the source must be in the target ("verbundene Unternehmen" is
	# not "Gesellschafter", "Abzinsung" is not "kurzfristig")
	content = [w for w in wa if len(w) >= 5]
	found = [w for w in content if any(x.startswith(w[:6]) or w.startswith(x[:6]) for x in wb if len(x) >= 5)]
	if not content:
		return True
	# the most specific (longest) word must be there too: "Anlagevermögen" is not "Umlaufvermögen"
	specific = max(content, key=len)
	return specific in found and len(found) / len(content) >= COVERAGE


def similarity(a, b):
	return difflib.SequenceMatcher(None, normalize(a), normalize(b)).ratio()


def main(skr04_path, skr42_path, out_path):
	source, target = leaves(skr04_path), leaves(skr42_path)
	by_root = {}
	for number, t in target.items():
		by_root.setdefault(t["root_type"], []).append((number, t))

	mapping, review, open_accounts = {}, [], []
	scores = {}
	for number, s in sorted(source.items()):
		if number in DROPPED:
			open_accounts.append(f"{number} {s['name']!r} (dropped after review)")
			continue
		if number in REVIEWED:
			mapping[number] = REVIEWED[number]
			scores[number] = 2.0  # reviewed by hand: always wins a shared target
			continue
		t = target.get(number)
		if t and same_number_compatible(s, t) and similarity(s["name"], t["name"]) >= SAME_NUMBER_CUTOFF:
			mapping[number] = number
			scores[number] = 1.0 + similarity(s["name"], t["name"])
			continue
		best = max(
			(
				(similarity(s["name"], c["name"]), n)
				for n, c in by_root.get(s["root_type"], [])
				if compatible(s, c)
			),
			default=(0, None),
		)
		if best[0] >= NAME_CUTOFF:
			mapping[number] = best[1]
			scores[number] = best[0]
			if best[0] < 0.85:
				review.append(
					f"{number} {s['name']!r} -> {best[1]} {target[best[1]]['name']!r} ({best[0]:.2f})"
				)
		else:
			open_accounts.append(f"{number} {s['name']!r}")

	# Never propose several SKR04 accounts for one SKR42 account: the switch would merge them, which
	# cannot be undone. Only the best match keeps the target; the others are left to a person.
	by_target = {}
	for number, target_number in mapping.items():
		by_target.setdefault(target_number, []).append(number)
	for target_number, numbers in by_target.items():
		if len(numbers) > 1:
			keep = max(numbers, key=lambda n: (scores.get(n, 0), n == target_number))
			for number in numbers:
				if number != keep:
					del mapping[number]
					open_accounts.append(
						f"{number} {source[number]['name']!r} (shares {target_number} with {keep})"
					)

	content = {
		"source_chart": "SKR04 mit Kontonummern",
		"target_chart": "SKR42 mit Kontonummern",
		"note": "Generated by tools/build_skr04_skr42_mapping.py. Proposals only: every row is confirmed in the Chart of Accounts Switch.",
		"accounts": mapping,
	}
	with open(out_path, "w", encoding="utf-8") as f:
		json.dump(content, f, indent=1, ensure_ascii=False, sort_keys=False)
		f.write("\n")
	print(
		f"{len(source)} SKR04 accounts: {len(mapping)} mapped ({sum(1 for k, v in mapping.items() if k == v)} same number), {len(open_accounts)} open",
		file=sys.stderr,
	)
	print("LOW CONFIDENCE:\n  " + "\n  ".join(review), file=sys.stderr)
	print("OPEN:\n  " + "\n  ".join(open_accounts), file=sys.stderr)


if __name__ == "__main__":
	main(*sys.argv[1:4])
