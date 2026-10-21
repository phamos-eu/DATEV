"""Parse the DATEV SKR42 Kontenrahmen PDF (two-column layout) into a flat CSV.

Usage: python -I parse_skr42.py skr42.pdf out.csv [skr04.json]
Columns: number, range_end, name, posten, klasse, klasse_title, flags, footnotes, page, col
Rows without a name (reserved "R" ranges) are dropped and reported on stderr.
"""

import csv
import json
import re
import sys

import pymupdf


Y_HEADER = 112
Y_FOOTER = 756
STOP = {
	"und",
	"oder",
	"bzw.",
	"sowie",
	"mit",
	"für",
	"von",
	"auf",
	"zu",
	"aus",
	"des",
	"der",
	"die",
	"das",
	"in",
	"im",
	"am",
	"an",
	"nach",
	"bei",
	"ohne",
	"über",
	"durch",
	"gegen",
	"zur",
	"zum",
	"vor",
	"bis",
	"ab",
	"als",
	"dem",
	"den",
	"sonst.",
	"etc.",
	"usw.",
	"nicht",
	"noch",
	"eine",
	"einem",
	"einer",
	"eines",
	"ein",
	"so",
	"wie",
	"ist",
	"sind",
	"s.",
}
FOOT = re.compile(r"^(.*[A-Za-zÄÖÜäöüß%.)])(\d{1,2})\)$")  # superscript footnote glued to a word
VOCAB = set()


def band(xr):
	"""xr is x relative to the column's number column (number tokens start at xr == 0)."""
	if xr < -50:
		return "posten"
	if xr < -4:
		return "flag"
	if xr < 14:
		return "number"
	if xr < 20:
		return "digit"
	return "name"


def calibrate(words):
	"""Return (left_numx, right_numx) from the two clusters of 4-digit tokens."""
	xs = sorted(round(w[0]) for w in words if re.fullmatch(r"\d{4}", w[4]) and w[1] > 100)
	gaps = [(xs[i + 1] - xs[i], i) for i in range(len(xs) - 1)]
	g, i = max(gaps)
	left, right = xs[: i + 1], xs[i + 1 :]

	def mode(v):
		return max(set(v), key=v.count)

	return mode(left), mode(right)


def split_footnote(t):
	m = FOOT.match(t)
	if m:
		return m.group(1), m.group(2)
	return t, None


def group_lines(tokens, tol=3):
	tokens = sorted(tokens)
	lines = []
	for y, x, t in tokens:
		if lines and abs(y - lines[-1][0]) <= tol:
			lines[-1][1].append((x, t))
		else:
			lines.append((y, [(x, t)]))
	return [(y, [t for x, t in sorted(ws)]) for y, ws in lines]


def join_lines(lines):
	"""lines: list of word lists -> one string, de-hyphenating line-end breaks."""
	out = []
	prev_last = False
	for words in lines:
		for i, w in enumerate(words):
			if out and prev_last and out[-1].endswith("-") and len(out[-1]) > 1:
				cand = out[-1][:-1] + w
				if cand.lower() in VOCAB or (w[:1].islower() and w not in STOP):
					out[-1] = cand
				else:
					if w[:1].islower():
						print(f"HYPHEN-KEPT: {out[-1]!r} + {w!r}", file=sys.stderr)
					out.append(w)
			else:
				out.append(w)
			prev_last = i == len(words) - 1
	s = " ".join(out)
	s = re.sub(r"\b(\d{4}) [09]\b", r"\1", s)  # "2929 0" (5-digit view) -> "2929"
	s = re.sub(r"\s+", " ", s).strip()
	return s


def build_vocab(doc, skr04):
	for page in doc:
		for w in page.get_text("words"):
			t, _ = split_footnote(w[4])
			if not t.endswith("-"):
				VOCAB.add(t.lower().strip(",.;:()"))
	if skr04:
		d = json.load(open(skr04, encoding="utf-8"))

		def walk(n):
			for k, v in n.items():
				if isinstance(v, dict):
					for t in k.split():
						VOCAB.add(t.lower().strip(",.;:()"))
					walk(v)

		walk(d["tree"])


def parse(pdf, skr04=None):
	doc = pymupdf.open(pdf)
	build_vocab(doc, skr04)
	rows = []
	dropped = []
	last_posten = None
	last_klasse = None
	for pno in range(len(doc)):
		page = doc[pno]
		words = page.get_text("words")
		header_words = [w for w in words if 80 <= round(w[1]) <= 95]
		if not any(re.fullmatch(r"\d", w[4]) for w in header_words):
			continue  # no class header: title page, legend
		numx = calibrate(words)
		split = numx[0] + 130
		for col in (0, 1):
			toks = []
			header = []
			for x0, y0, _x1, _y1, t, *_ in words:
				c = 0 if x0 < split else 1
				if c != col:
					continue
				xr = x0 - numx[col]
				y = round(y0)
				if y < Y_HEADER:
					if 80 <= y <= 95 and xr >= 20:
						header.append((y, xr, t))
					continue
				if y > Y_FOOTER:
					continue
				toks.append((y, xr, t))
			klasse = "".join(t for y, x, t in header if re.fullmatch(r"\d", t))
			ktitle = " ".join(t for y, x, t in sorted(header) if not re.fullmatch(r"\d", t))
			if klasse != last_klasse:
				last_posten = None
				last_klasse = klasse
			posten_lines = group_lines([(y, x, t) for y, x, t in toks if band(x) == "posten"])
			labels = []
			cur = []
			cur_y = None
			prev_y = None
			for y, ws in posten_lines:
				if prev_y is not None and y - prev_y > 15:
					labels.append((cur_y, join_lines(cur)))
					cur = []
					cur_y = None
				if cur_y is None:
					cur_y = y
				cur.append([split_footnote(w)[0] for w in ws])
				prev_y = y
			if cur:
				labels.append((cur_y, join_lines(cur)))

			other = group_lines([(y, x, t) for y, x, t in toks if band(x) != "posten"])
			accounts = []
			for y, _ws in other:
				line_toks = sorted((x, t) for (yy, x, t) in toks if abs(yy - y) <= 3 and band(x) != "posten")
				nums = [t for x, t in line_toks if band(x) == "number" and re.fullmatch(r"-?\d{4}", t)]
				digits = [t for x, t in line_toks if band(x) == "digit" and re.fullmatch(r"\d", t)]
				flags = [t for x, t in line_toks if band(x) == "flag"]
				names = [t for x, t in line_toks if band(x) == "name"]
				if nums and not nums[0].startswith("-"):
					accounts.append(
						{
							"number": nums[0],
							"digit": digits[0] if digits else "",
							"y": y,
							"flags": flags,
							"name_lines": [],
							"range_end": "",
							"foot": [],
						}
					)
					if names:
						accounts[-1]["name_lines"].append(names)
					continue
				if not accounts:
					print(
						f"WARN p{pno+1} c{col} y{y}: orphan tokens {[t for x, t in line_toks]}",
						file=sys.stderr,
					)
					continue
				acc = accounts[-1]
				if nums:
					acc["range_end"] = nums[0][1:]
				if flags:
					acc["flags"] += flags
				if names:
					acc["name_lines"].append(names)
			for acc in accounts:
				clean = []
				for ln in acc["name_lines"]:
					kept = []
					for t in ln:
						t, fn = split_footnote(t)
						if fn:
							acc["foot"].append(fn)
						kept.append(t)
					clean.append(kept)
				name = join_lines(clean)
				lab = [txt for ly, txt in labels if ly - 5 <= acc["y"]]
				if lab:
					last_posten = lab[-1]
				row = {
					"number": acc["number"],
					"digit": acc["digit"],
					"range_end": acc["range_end"],
					"name": name,
					"posten": last_posten or "",
					"klasse": klasse,
					"klasse_title": ktitle,
					"flags": " ".join(acc["flags"]),
					"footnotes": " ".join(acc["foot"]),
					"page": pno + 1,
					"col": col,
				}
				if not name:
					dropped.append(row)
					continue
				rows.append(row)
	# a Posten label broken at a column end continues at the top of the next column
	for i, r in enumerate(rows):
		if r["posten"].endswith("-"):
			nxt = next((x["posten"] for x in rows[i:] if x["posten"] != r["posten"]), "")
			merged = join_lines([r["posten"].split(), nxt.split()])
			for x in rows:
				if x["posten"] in (r["posten"], nxt):
					x["posten"] = merged
	# 5-digit sub-accounts (digit != 0) and repeated numbers are not separate 4-digit accounts
	seen = set()
	unique = []
	for r in rows:
		if r["number"] in seen or (r["digit"] and r["digit"] != "0"):
			print(
				f"skipped duplicate/sub-account {r['number']} {r['digit']} {r['name'][:60]!r} (p{r['page']})",
				file=sys.stderr,
			)
			continue
		seen.add(r["number"])
		unique.append(r)
	rows = unique
	print(
		f"dropped {len(dropped)} unnamed rows (reserved ranges): "
		+ ", ".join(
			f"{r['number']}{'-'+r['range_end'] if r['range_end'] else ''}[{r['flags']}]" for r in dropped
		),
		file=sys.stderr,
	)
	return rows


if __name__ == "__main__":
	rows = parse(sys.argv[1], sys.argv[3] if len(sys.argv) > 3 else None)
	with open(sys.argv[2], "w", newline="", encoding="utf-8") as f:
		w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
		w.writeheader()
		w.writerows(rows)
	print(len(rows), "accounts")
