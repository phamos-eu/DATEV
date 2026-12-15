// Copyright (c) 2026, phamos GmbH and contributors
// For license information, please see license.txt

// Chart of Accounts Switch (GitLab #84): map every ledger account of a company to an account of
// another chart of accounts. The server does all checks; this script only speeds up the work.

const SWITCH_METHOD = "datev.datev.coa_switch";

frappe.ui.form.on("Chart of Accounts Switch", {
	setup(frm) {
		// the target picker only offers accounts with the row's root type
		frm.set_query("target_account", "accounts", (doc, cdt, cdn) => {
			const row = locals[cdt][cdn];
			return {
				query: `${SWITCH_METHOD}.get_target_account_labels`,
				params: { switch: doc.name, root_type: row.root_type },
			};
		});
		set_warning_formatter();
	},

	onload(frm) {
		if (frm.is_new()) {
			set_target_chart_options(frm);
		}
	},

	company(frm) {
		set_target_chart_options(frm);
	},

	refresh(frm) {
		// rows come from the company's accounts only (Reload Accounts), never by hand
		frm.set_df_property("accounts", "cannot_add_rows", true);
		frm.set_df_property("accounts", "cannot_delete_rows", true);
		setup_step_filter(frm);
		if (frm.wizard_doc !== frm.doc.name) {
			// another switch, or the first load: start at the step the data points to
			frm.wizard_doc = frm.doc.name;
			frm.wizard_step = null;
			frm.coa_plan = null;
			frm.coa_unused_list = false;
			frm.coa_defaults_open = undefined;
		}
		if (frm.wizard_status !== frm.doc.status) {
			// queued, running, completed or failed: show the step that belongs to the new status
			frm.wizard_status = frm.doc.status;
			frm.wizard_step = null;
		}
		if (!frm.wizard_step || is_locked_step(frm)) {
			frm.wizard_step = current_step(frm);
		}
		if (["Queued", "Running"].includes(frm.doc.status)) {
			setTimeout(() => frm.reload_doc(), 10000);
		}
		show_step(frm, frm.wizard_step);
	},
});

frappe.ui.form.on("Chart of Accounts Switch Account", {
	// a change by hand is a decision of its own
	action(frm, cdt, cdn) {
		mark_manual(frm, cdt, cdn);
	},
	target_account(frm, cdt, cdn) {
		mark_manual(frm, cdt, cdn);
	},
	confirmed(frm) {
		render_wizard(frm);
	},
});

function mark_manual(frm, cdt, cdn) {
	const row = locals[cdt][cdn];
	frappe.model.set_value(cdt, cdn, { proposal: "Manual", confirmed: row.action ? 1 : 0 });
	render_wizard(frm);
}

function set_target_chart_options(frm) {
	if (!frm.doc.company) {
		return;
	}
	frappe.db.get_value("Company", frm.doc.company, "country").then(({ message }) => {
		frappe.call({
			method: "erpnext.accounts.doctype.account.chart_of_accounts.chart_of_accounts.get_charts_for_country",
			args: { country: message.country, with_standard: true },
			callback: ({ message: charts }) => {
				frm.set_df_property("target_chart", "options", charts || []);
				// An Autocomplete reads df.options only when it is built; give the loaded
				// list to the control as well, or the picker stays empty.
				frm.get_field("target_chart").set_data(charts || []);
			},
		});
	});
}

// ---------------------------------------------------------------------------
// Wizard (GitLab #94): the switch as a row of steps above the table.
//
// Every row belongs to exactly one of the three row steps: a row with a warning to "Warnings",
// any other row with ledger entries to "Accounts with bookings", the rest to "Unused accounts".
// The step a switch opens on is computed from the rows and its status; nothing is stored.
// ---------------------------------------------------------------------------

const ROW_STEPS = ["bookings", "warnings", "unused"];
// colour of a step's count while rows are open: orange must be done, yellow needs a look,
// blue is optional (unused accounts follow their proposal anyway)
const STEP_COLORS = { bookings: "orange", warnings: "yellow", unused: "blue" };

// the fields of the Account Number Length section, per step (GitLab #99)
const LENGTH_FIELDS = {
	setup: ["source_account_number_length", "account_number_length", "personenkonto_rule"],
	numbers: [
		"debtor_number_start",
		"debtor_number_end",
		"creditor_number_start",
		"creditor_number_end",
		"temporary_against_account_number",
		"opening_against_account_number",
	],
};

// the switch changes the account number length: then the Number ranges step is shown; its
// ranges are proposed by the server when the switch is saved
function length_changes(frm) {
	const now = cint(frm.doc.source_account_number_length);
	const after = cint(frm.doc.account_number_length);
	return Boolean(now && after && now !== after);
}

function get_steps(frm) {
	const steps = [
		{
			key: "setup",
			label: __("Setup"),
			help: __(
				"Company, target chart and the account number length after the switch. Reload Accounts brings in accounts created since this switch was saved; decisions already taken stay."
			),
		},
		{
			key: "bookings",
			label: __("Accounts with bookings"),
			help: __(
				"These accounts have ledger entries. Each one needs a decision (Map to Target or Keep) and a confirmation."
			),
		},
		{
			key: "warnings",
			label: __("Warnings"),
			help: __(
				"The decision on these rows needs a second look. Read the warning, then confirm the row or change it."
			),
		},
		{
			key: "unused",
			label: __("Unused accounts"),
			help: __(
				"Accounts without ledger entries. They follow their proposal; change a row only where the proposal is wrong."
			),
		},
		{
			key: "numbers",
			label: __("Number ranges"),
			help: __(
				"The account number length changes, so the Debitoren and Kreditoren ranges and the 9090 and 9000 accounts change with it. They are proposed from DATEV Settings; change them if the Steuerberater wants other ranges."
			),
		},
		{
			key: "review",
			label: __("Steuerberater review"),
			help: __(
				"Optional: export the mapping to Excel for the Steuerberater and import the reviewed file. Skip this step if no review is needed."
			),
		},
		{
			key: "dry_run",
			label: __("Dry run"),
			help: __(
				"Shows what the switch would do, without changing anything. The switch can only run without blockers."
			),
		},
		{
			key: "run",
			label: __("Run"),
			help: __(
				"Renumbers, merges and removes the accounts in one transaction. Make a backup of the site first."
			),
		},
		{
			key: "after",
			label: __("After the switch"),
			help: __(
				"Check the default accounts, refresh the DATEV fields of submitted records, then compare one old and one new DATEV export."
			),
		},
	];
	return steps.filter((s) => s.key !== "numbers" || (frm && length_changes(frm)));
}

function row_step(row) {
	if (row.warning) {
		return "warnings";
	}
	return row.gl_entries ? "bookings" : "unused";
}

function is_open(row) {
	return !(row.action && row.confirmed);
}

function step_counts(frm) {
	const counts = {};
	for (const key of ROW_STEPS) {
		counts[key] = { rows: 0, open: 0 };
	}
	for (const row of frm.doc.accounts || []) {
		const count = counts[row_step(row)];
		count.rows += 1;
		if (is_open(row)) {
			count.open += 1;
		}
	}
	return counts;
}

// the steps that can be opened in the switch's current status
function available_steps(frm) {
	if (frm.is_new()) {
		return ["setup"];
	}
	if (["Queued", "Running"].includes(frm.doc.status)) {
		return ["run"];
	}
	if (frm.doc.status === "Completed") {
		return ["run", "after"];
	}
	return [
		"setup",
		...ROW_STEPS,
		...(length_changes(frm) ? ["numbers"] : []),
		"review",
		"dry_run",
		"run",
	];
}

function is_locked_step(frm) {
	return !reachable_steps(frm).includes(frm.wizard_step);
}

// why a step cannot be left forward yet, or "" (GitLab #97): the rows of Accounts with bookings
// and Warnings must all be confirmed, and the switch runs only after a dry run without blockers
function step_gate(frm, key) {
	if (!["Draft", "Failed"].includes(frm.doc.status)) {
		return "";
	}
	if (["bookings", "warnings"].includes(key)) {
		const open = step_counts(frm)[key].open;
		return open ? __("{0} rows in this step still need a confirmed decision.", [open]) : "";
	}
	if (key === "dry_run" && !dry_run_ok(frm)) {
		return __("Run the dry run on the saved mapping; it must show no blockers.");
	}
	return "";
}

// the last dry run belongs to the saved mapping as it is now and found no blockers
function dry_run_ok(frm) {
	const plan = current_plan(frm);
	return Boolean(plan && !plan.counts.blockers);
}

// the last dry run, if it was made for the saved mapping as it is now
function current_plan(frm) {
	const last = frm.coa_plan;
	return last && last.modified === frm.doc.modified && !frm.is_dirty() ? last.plan : null;
}

// the steps that can be opened now: going back is always possible, going forward stops at the
// first step whose gate is closed
function reachable_steps(frm) {
	const reachable = [];
	for (const key of available_steps(frm)) {
		reachable.push(key);
		if (step_gate(frm, key)) {
			break;
		}
	}
	return reachable;
}

// the step the data points to: the first step that still has open rows to decide
function current_step(frm) {
	if (frm.is_new()) {
		return "setup";
	}
	if (["Queued", "Running", "Failed"].includes(frm.doc.status)) {
		return "run";
	}
	if (frm.doc.status === "Completed") {
		return "after";
	}
	const counts = step_counts(frm);
	return ["bookings", "warnings"].find((key) => counts[key].open) || "dry_run";
}

// the table shows only the rows of the open step; other steps hide it
function setup_step_filter(frm) {
	const grid = frm.fields_dict.accounts.grid;
	if (grid.coa_step_filter) {
		return;
	}
	grid.coa_step_filter = true;
	const get_data = grid.get_data.bind(grid);
	grid.get_data = (filter_field) => {
		const data = get_data(filter_field) || [];
		const step = frm.wizard_step;
		return ROW_STEPS.includes(step) ? data.filter((row) => row_step(row) === step) : data;
	};
}

function show_step(frm, key) {
	const reachable = reachable_steps(frm);
	if (!reachable.includes(key)) {
		key = reachable[reachable.length - 1];
	}
	const changed = frm.wizard_step !== key;
	frm.wizard_step = key;
	// Unused accounts is a summary line; its list opens on request (GitLab #98)
	const with_rows = ROW_STEPS.includes(key) && (key !== "unused" || frm.coa_unused_list);
	// the rows are a list of cards with their instruction (GitLab #94); the table is one click away
	const with_table = with_rows && Boolean(frm.coa_table_view);
	frm.coa_list = with_rows && !with_table ? build_decision_list(frm, key, changed) : null;
	frm.toggle_display(["section_break_accounts", "accounts"], with_table);
	// the Account Number Length section shows the fields of the open step only
	const length_fields = LENGTH_FIELDS[key] || [];
	frm.toggle_display(
		"section_break_length",
		Boolean(length_fields.length && frm.doc.source_account_number_length)
	);
	for (const fields of Object.values(LENGTH_FIELDS)) {
		frm.toggle_display(fields, fields === length_fields);
	}
	if (with_table) {
		const grid = frm.fields_dict.accounts.grid;
		if (changed && grid.grid_pagination) {
			grid.grid_pagination.page_index = 1;
		}
		if (set_warning_column(grid, key === "warnings")) {
			grid.reset_grid();
		} else {
			grid.refresh();
		}
	}
	render_wizard(frm);
}

// in the Warnings step the warning is a column of its own, so it can be read without opening the row;
// returns whether the columns changed. The state is read from the grid's docfields, which Frappe
// keeps per document, so opening another switch starts again from the doctype's columns.
function set_warning_column(grid, show) {
	const warning = (grid.docfields || []).find((df) => df.fieldname === "warning");
	if (!warning || Boolean(warning.in_list_view) === show) {
		return false;
	}
	const widths = show
		? { account: 2, target_account: 2, warning: 3 }
		: { account: 4, target_account: 3, warning: 0 };
	for (const df of grid.docfields) {
		if (df.fieldname in widths) {
			df.columns = widths[df.fieldname];
		}
	}
	warning.in_list_view = show ? 1 : 0;
	return true;
}

function step_status_message(frm, key) {
	if (key === "run" && ["Queued", "Running"].includes(frm.doc.status)) {
		return __("The switch is running in the background. This page reloads by itself.");
	}
	if (frm.doc.status === "Failed") {
		return __(
			"The last run failed and was rolled back; nothing was changed. See the log, adjust the mapping and run again."
		);
	}
	if (key === "run" && frm.doc.status === "Completed") {
		return __("The switch is done.");
	}
	if (key === "setup" && frm.is_new()) {
		return __(
			"Pick the company and the target chart, then save. The accounts are loaded with a proposal for each."
		);
	}
	return "";
}

// buttons of a step: [label, action, primary]
function step_actions(frm, key) {
	// the after-steps carry their buttons in their checklist (`after_body`)
	if (frm.is_new() || !["Draft", "Failed"].includes(frm.doc.status)) {
		return [];
	}
	const acceptable = (frm.doc.accounts || []).filter(
		(r) => row_step(r) === key && r.action && !r.confirmed
	).length;
	const actions = [];
	if (["bookings", "unused"].includes(key) && acceptable) {
		actions.push([__("Accept all in this step ({0})", [acceptable]), "accept_step", true]);
	}
	if (key === "unused") {
		actions.push([
			frm.coa_unused_list ? __("Hide the list") : __("Show the list"),
			"toggle_unused",
			false,
		]);
	}
	if (ROW_STEPS.includes(key) && (key !== "unused" || frm.coa_unused_list)) {
		actions.push([
			frm.coa_table_view ? __("Show as list") : __("Show as table"),
			"toggle_table",
			false,
		]);
	}
	return actions.concat(
		{
			setup: [[__("Reload Accounts"), "reload", false]],
			review: [
				[__("Export to Excel"), "export", false],
				[__("Import from Excel"), "import", false],
			],
			dry_run: [
				[current_plan(frm) ? __("Run the dry run again") : __("Dry Run"), "dry_run", true],
			],
			run: dry_run_ok(frm) ? [[__("Run Switch"), "run", true]] : [],
		}[key] || []
	);
}

const STEP_ACTIONS = {
	accept_step: (frm) => accept_step(frm, frm.wizard_step),
	reload: (frm) => call_and_reload(frm, "reload_accounts"),
	export: (frm) => export_mapping(frm),
	import: (frm) => import_mapping(frm),
	dry_run: (frm) => run_dry_run(frm),
	keep_in_use: (frm) => keep_accounts_in_use(frm),
	confirm_warning: (frm, button) => {
		const group = frm.coa_warning_groups[cint(button.getAttribute("data-group"))];
		confirm_warning(frm, group.warning);
	},
	toggle_table: (frm) => {
		frm.coa_table_view = !frm.coa_table_view;
		show_step(frm, frm.wizard_step);
	},
	toggle_unused: (frm) => {
		frm.coa_unused_list = !frm.coa_unused_list;
		show_step(frm, "unused");
	},
	open_export: () => frappe.set_route("datev"),
	run: (frm) => run_switch(frm),
	defaults: (frm) => show_default_accounts(frm),
	refresh_fields: (frm) => {
		// DATEV Settings opens its Fill DATEV Fields dialog with "refresh" ticked
		frappe.route_options = { refresh_datev_fields: 1 };
		frappe.set_route("Form", "DATEV Settings", frm.doc.company);
	},
};

function render_wizard(frm) {
	const field = frm.get_field("overview");
	const esc = frappe.utils.escape_html;
	const steps = get_steps(frm);
	const available = available_steps(frm);
	const reachable = reachable_steps(frm);
	const counts = frm.is_new() ? {} : step_counts(frm);
	const key = frm.wizard_step;
	const gate = step_gate(frm, key);
	const step = steps.find((s) => s.key === key);

	const bar = steps
		.map((s, index) => {
			const count = counts[s.key];
			let badge = "";
			if (count && count.rows) {
				badge = count.open
					? `<span class="indicator-pill ${STEP_COLORS[s.key]}">${count.open}</span>`
					: `<span class="indicator-pill green" title="${esc(__("Done"))}">✓</span>`;
			}
			const active = s.key === key;
			return `<button type="button" class="btn btn-sm ${
				active ? "btn-primary" : "btn-default"
			}" data-step="${s.key}" ${reachable.includes(s.key) ? "" : "disabled"} ${
				active ? 'aria-current="step"' : ""
			} style="margin: 0 var(--margin-xs) var(--margin-xs) 0">${index + 1}. ${esc(
				s.label
			)} ${badge}</button>`;
		})
		.join("");

	const index = steps.indexOf(step);
	const previous = steps
		.slice(0, index)
		.reverse()
		.find((s) => available.includes(s.key));
	const next = steps.slice(index + 1).find((s) => available.includes(s.key));

	const count = counts[key];
	const progress =
		count && count.rows && key !== "unused"
			? `<p>${__("{0} of {1} rows still need a confirmed decision.", [
					count.open,
					count.rows,
			  ])}</p>`
			: "";
	const status = step_status_message(frm, key);
	const actions = step_actions(frm, key)
		.map(
			([label, action, primary]) =>
				`<button type="button" class="btn btn-sm ${
					primary ? "btn-primary" : "btn-default"
				}" data-action="${action}" style="margin-right: var(--margin-xs)">${esc(
					label
				)}</button>`
		)
		.join("");
	const nav = `
		${
			previous
				? `<button type="button" class="btn btn-sm btn-default" data-step="${
						previous.key
				  }">← ${esc(__("Back"))}</button>`
				: ""
		}
		${
			next
				? `<button type="button" class="btn btn-sm ${
						gate ? "btn-default" : "btn-primary"
				  }" data-step="${next.key}" ${
						gate ? `disabled title="${esc(gate)}"` : ""
				  } style="margin-left: var(--margin-xs)">${esc(__("Next"))}: ${esc(
						next.label
				  )} →</button>`
				: ""
		}`;

	// the decision list lives on between renders, so a field keeps its focus while counts update
	const focused =
		frm.coa_list && $.contains(frm.coa_list[0], document.activeElement)
			? document.activeElement
			: null;
	if (frm.coa_list) {
		frm.coa_list.detach();
	}
	field.$wrapper.html(`
		<nav aria-label="${esc(__("Steps of the switch"))}">${bar}</nav>
		<div style="margin-top: var(--margin-md); padding: var(--padding-md); border: 1px solid var(--border-color); border-radius: var(--border-radius-md)">
			<h5 style="margin-top: 0">${index + 1}. ${esc(step.label)}</h5>
			${status ? `<p><strong>${esc(status)}</strong></p>` : ""}
			<p class="text-muted">${esc(step.help)}</p>
			${progress}
			${step_body(frm, key)}
			${frm.coa_list ? '<div data-decisions style="margin-bottom: var(--margin-md)"></div>' : ""}
			${gate && next ? `<p class="text-muted small">${esc(__("To go on:"))} ${esc(gate)}</p>` : ""}
			<div style="display: flex; flex-wrap: wrap; justify-content: space-between; gap: var(--margin-sm)">
				<div>${actions}</div>
				<div>${nav}</div>
			</div>
		</div>
		${frm.is_new() ? "" : render_tiles(frm)}`);

	if (frm.coa_list) {
		field.$wrapper.find("[data-decisions]").append(frm.coa_list);
		if (focused) {
			focused.focus();
		}
	}
	field.$wrapper
		.off("click.coa_wizard")
		.on("click.coa_wizard", "[data-step]", (event) => {
			show_step(frm, $(event.currentTarget).attr("data-step"));
		})
		.on("click.coa_wizard", "[data-action]", (event) => {
			STEP_ACTIONS[$(event.currentTarget).attr("data-action")](frm, event.currentTarget);
		})
		.on("change.coa_wizard", "[data-check]", (event) => {
			set_after_check(
				frm,
				$(event.currentTarget).attr("data-check"),
				event.currentTarget.checked
			);
		});
	if (key === "after" && frm.doc.status === "Completed" && frm.coa_defaults_open === undefined) {
		load_defaults_check(frm);
	}
}

// the coloured counts of the whole switch; a count that belongs to a step opens it
function render_tiles(frm) {
	const esc = frappe.utils.escape_html;
	const rows = frm.doc.accounts || [];
	const count = (test) => rows.filter(test).length;
	const first_step = (test) =>
		ROW_STEPS.find((key) => rows.some((r) => row_step(r) === key && test(r)));
	const need_decision = (r) => r.gl_entries && is_open(r);
	const proposed = (r) => r.action && r.proposal && r.proposal !== "Manual" && !r.confirmed;
	const tiles = [
		[__("Ledger Accounts"), rows.length, "", null],
		[__("Need a decision"), count(need_decision), "orange", first_step(need_decision)],
		[__("Proposals to check"), count(proposed), "blue", first_step(proposed)],
		[__("Warnings"), count((r) => r.warning), "yellow", "warnings"],
		[__("Map to Target"), count((r) => r.action === "Map to Target"), "", null],
		[__("Keep"), count((r) => r.action === "Keep"), "", null],
		[__("Remove"), count((r) => r.action === "Remove"), "", null],
	];
	const editable = available_steps(frm).includes("bookings");
	const html = tiles
		.map(([label, value, color, step]) => {
			const pill = `<span class="h5 ${
				color && value ? `indicator-pill ${color}` : ""
			}">${value}</span>`;
			const body = `<div class="text-muted small">${esc(label)}</div>${pill}`;
			return `<div class="col-sm-3 col-6" style="margin-top: var(--margin-md)">${
				step && value && editable
					? `<button type="button" class="btn btn-link" data-step="${step}" style="padding: 0; text-align: left" title="${esc(
							__("Open the step")
					  )}">${body}</button>`
					: body
			}</div>`;
		})
		.join("");
	return `<div class="row">${html}</div>`;
}

// "Accept all in this step" (GitLab #97): the server confirms the step's rows that have an action;
// unsaved changes are saved first, so they are not lost when the form reloads
function accept_step(frm, step) {
	const accept = () =>
		frappe
			.xcall(`${SWITCH_METHOD}.accept_step`, { name: frm.doc.name, step })
			.then((count) => {
				frappe.show_alert({
					message: __("{0} rows confirmed", [count]),
					indicator: "green",
				});
				frm.reload_doc();
			});
	if (frm.is_dirty()) {
		frm.save().then(accept);
	} else {
		accept();
	}
}

// the same warning on several open rows: read it once, confirm all of them (Warnings step)
function warning_groups(frm) {
	const editable = ["Draft", "Failed"].includes(frm.doc.status);
	const groups = {};
	for (const row of frm.doc.accounts || []) {
		if (row_step(row) === "warnings" && row.action && !row.confirmed) {
			(groups[row.warning] = groups[row.warning] || []).push(row);
		}
	}
	frm.coa_warning_groups = Object.entries(groups)
		.filter(([, rows]) => rows.length > 1)
		.map(([warning, rows]) => ({ warning, rows }))
		.sort((a, b) => b.rows.length - a.rows.length);
	if (!editable || !frm.coa_warning_groups.length) {
		return "";
	}
	const esc = frappe.utils.escape_html;
	const items = frm.coa_warning_groups
		.map(
			(group, index) => `<div style="${INSTRUCTION_STYLE} ${
				TONES.yellow
			} display: flex; gap: var(--margin-sm); align-items: flex-start; justify-content: space-between; flex-wrap: wrap">
				<div style="flex: 1; min-width: 240px">
					<div>${esc(row_warning(frm, group.rows[0]))}</div>
					<details class="small"><summary>${esc(__("{0} rows", [group.rows.length]))}</summary>${group.rows
				.map(
					(r) =>
						`<div>${esc(r.account_number || "")} ${esc(
							r.account_name || r.account
						)} → ${esc(r.target_account || __(r.action))}</div>`
				)
				.join("")}</details>
				</div>
				<button type="button" class="btn btn-xs btn-default" data-action="confirm_warning" data-group="${index}">${esc(
				__("Confirm these {0} rows", [group.rows.length])
			)}</button>
			</div>`
		)
		.join("");
	return `<h6>${esc(__("Warnings on several rows"))}</h6>
		<p class="text-muted small">${esc(
			__(
				"Read the warning and the rows it applies to; if it is fine for all of them, confirm them at once. The other rows are below."
			)
		)}</p>
		${items}`;
}

function confirm_warning(frm, warning) {
	const confirm = () =>
		frappe
			.xcall(`${SWITCH_METHOD}.confirm_warning`, { name: frm.doc.name, warning })
			.then((count) => {
				frappe.show_alert({
					message: __("{0} rows confirmed", [count]),
					indicator: "green",
				});
				frm.reload_doc();
			});
	if (frm.is_dirty()) {
		frm.save().then(confirm);
	} else {
		confirm();
	}
}

function call_and_reload(frm, method) {
	frappe
		.xcall(`${SWITCH_METHOD}.${method}`, { name: frm.doc.name })
		.then(() => frm.reload_doc());
}

function export_mapping(frm) {
	const url = `/api/method/${SWITCH_METHOD}.export_mapping?name=${encodeURIComponent(
		frm.doc.name
	)}`;
	window.open(url);
}

function import_mapping(frm) {
	new frappe.ui.FileUploader({
		restrictions: { allowed_file_types: [".xlsx"] },
		on_success: (file) => {
			frappe
				.xcall(`${SWITCH_METHOD}.import_mapping`, {
					name: frm.doc.name,
					file_url: file.file_url,
				})
				.then((count) => {
					frappe.show_alert({
						message: __("{0} rows changed", [count]),
						indicator: "green",
					});
					frm.reload_doc();
				});
		},
	});
}

// what the panel shows below the step's help text (GitLab #98)
function step_body(frm, key) {
	if (frm.is_new()) {
		return "";
	}
	if (key === "unused") {
		return unused_summary(frm);
	}
	if (key === "warnings") {
		return warning_groups(frm);
	}
	if (key === "setup" || key === "numbers") {
		return length_example(frm);
	}
	if (key === "dry_run") {
		const plan = current_plan(frm);
		if (plan) {
			return render_plan(frm, plan);
		}
		return frm.coa_plan
			? `<p class="text-muted">${frappe.utils.escape_html(
					__("The mapping changed since the last dry run. Run it again.")
			  )}</p>`
			: "";
	}
	if (key === "run") {
		return run_body(frm);
	}
	if (key === "after" && frm.doc.status === "Completed") {
		return after_body(frm);
	}
	return "";
}

// what the new length does to a number, with an example of each kind (GitLab #99)
function length_example(frm) {
	if (!length_changes(frm)) {
		return "";
	}
	const now = cint(frm.doc.source_account_number_length);
	const after = cint(frm.doc.account_number_length);
	const person_at_end = frm.doc.personenkonto_rule !== "Zeros after the first digit";
	// zeros at the end, or after the first digit; only used to make numbers longer here
	const lengthen = (number, length, at_end) => {
		const zeros = "0".repeat(length - number.length);
		return at_end ? number + zeros : number[0] + zeros + number.slice(1);
	};
	// the shorter side of the example is the plain one: 1200 and 10001
	const short = Math.min(now, after);
	const long = Math.max(now, after);
	const sachkonto = ["1" + "2".padEnd(short - 1, "0")];
	sachkonto.push(lengthen(sachkonto[0], long, true));
	const person = ["1" + "1".padStart(short, "0")];
	person.push(lengthen(person[0], long + 1, person_at_end));
	if (after < now) {
		sachkonto.reverse();
		person.reverse();
	}
	const text = __("Sachkonto {0} becomes {1}; Personenkonto {2} becomes {3}.", [
		...sachkonto,
		...person,
	]);
	const note =
		after < now
			? __(
					"Shorter numbers need zeros at those places; numbers without them block the dry run."
			  )
			: "";
	return `<p>${frappe.utils.escape_html(text)} ${frappe.utils.escape_html(note)}</p>`;
}

// old and new number of every account and Personenkonto whose number changes
function numbers_table(plan) {
	const esc = frappe.utils.escape_html;
	const numbers = plan.numbers || [];
	if (!numbers.length) {
		return "";
	}
	const rows = numbers
		.map(
			(n) =>
				`<tr><td>${esc(n.account)}</td><td>${esc(n.old)}</td><td>${esc(n.new)}</td></tr>`
		)
		.join("");
	return `<details><summary>${esc(__("{0} numbers change", [numbers.length]))}</summary>
		<div style="max-height: 320px; overflow: auto">
		<table class="table table-sm"><thead><tr><th>${esc(__("Account"))}</th><th>${esc(
		__("Now")
	)}</th><th>${esc(__("After the switch"))}</th></tr></thead><tbody>${rows}</tbody></table>
		</div></details>`;
}

// ---------------------------------------------------------------------------
// Decision list: the rows of a step as cards with their instruction and controls, so no row has
// to be opened to see what to do
// ---------------------------------------------------------------------------

const LIST_PAGE = 50;
const ACTIONS = ["Map to Target", "Keep", "Remove"];
// colours of the instruction box; Frappe's theme variables, so dark mode follows
const INSTRUCTION_STYLE =
	"margin: var(--margin-xs) 0; padding: var(--padding-xs) var(--padding-sm); border-radius: var(--border-radius-sm);";
const TONES = {
	yellow: "background: var(--bg-yellow); color: var(--text-on-yellow)",
	orange: "background: var(--bg-orange); color: var(--text-on-orange)",
	blue: "background: var(--bg-blue); color: var(--text-on-blue)",
	green: "background: var(--bg-green); color: var(--text-on-green)",
};

function build_decision_list(frm, key, step_changed) {
	if (step_changed || !frm.coa_list_state || frm.coa_list_state.key !== key) {
		// open rows only by default: a confirmed row leaves the list, the next one takes its place
		frm.coa_list_state = { key, shown: LIST_PAGE, open_only: true };
	}
	const state = frm.coa_list_state;
	const all = (frm.doc.accounts || []).filter((r) => row_step(r) === key);
	const open = all.filter(is_open);
	// open rows first, so the work is at the top; the order stays while the step is open
	const rows = (state.open_only ? open : [...open, ...all.filter((r) => !is_open(r))]).slice(
		0,
		state.shown
	);
	const total = state.open_only ? open.length : all.length;
	const esc = frappe.utils.escape_html;
	const chip = (label, active, value) =>
		`<button type="button" class="btn btn-xs ${
			active ? "btn-primary" : "btn-default"
		}" data-open-only="${value}" aria-pressed="${active}">${esc(label)}</button>`;
	const $list = $(`<div class="coa-decisions">
		<div style="display: flex; gap: var(--margin-xs); align-items: center; margin-bottom: var(--margin-sm)">
			${chip(__("All ({0})", [all.length]), !state.open_only, 0)}
			${chip(__("Open ({0})", [open.length]), state.open_only, 1)}
			<span class="text-muted small" style="margin-left: auto">${esc(
				__(
					"Confirm takes the row off the list and puts the next one in its place; Undo last brings it back. Ctrl+S saves."
				)
			)}</span>
		</div>
		<div data-cards>${rows.map((row) => decision_card(frm, row)).join("")}</div>
		${
			total > rows.length
				? `<button type="button" class="btn btn-xs btn-default" data-more>${esc(
						__("Show {0} more", [Math.min(LIST_PAGE, total - rows.length)])
				  )}</button>`
				: ""
		}
		${rows.length ? "" : `<p class="text-muted">${esc(__("No rows to decide in this step."))}</p>`}
	</div>`);
	bind_decision_list(frm, $list);
	return $list;
}

function decision_card(frm, row) {
	const esc = frappe.utils.escape_html;
	const editable = ["Draft", "Failed"].includes(frm.doc.status);
	const disabled = editable ? "" : "disabled";
	const options = ["", ...ACTIONS]
		.map(
			(a) =>
				`<option value="${esc(a)}" ${row.action === a ? "selected" : ""}>${esc(
					a ? __(a) : __("No decision")
				)}</option>`
		)
		.join("");
	const facts = [
		__(row.root_type || ""),
		row.gl_entries ? __("{0} ledger entries", [row.gl_entries]) : __("no ledger entries"),
		format_currency(row.balance || 0, row.account_currency),
	].join(" · ");
	return `<div class="coa-card" data-row="${esc(
		row.name
	)}" style="border: 1px solid var(--border-color); border-radius: var(--border-radius-md); padding: var(--padding-sm) var(--padding-md); margin-bottom: var(--margin-sm); background: var(--card-bg)">
		<div style="display: flex; justify-content: space-between; align-items: flex-start; gap: var(--margin-sm)">
			<div style="flex: 1; min-width: 0; overflow-wrap: anywhere">
				<div><strong>${esc(row.account_number || "")}</strong> ${esc(
		row.account_name || row.account
	)}</div>
				<div class="text-muted small">${esc(facts)}</div>
			</div>
			<div style="display: flex; gap: var(--margin-xs); flex-shrink: 0">
				<button type="button" class="btn btn-xs btn-default" data-undo ${disabled}>${esc(
		__("Undo last")
	)}</button>
				<button type="button" class="btn btn-xs btn-primary" data-confirm ${disabled}></button>
			</div>
		</div>
		<div data-instruction></div>
		<div style="display: flex; gap: var(--margin-sm); align-items: center; flex-wrap: wrap">
			<select class="form-control input-xs" data-field="action" aria-label="${esc(
				__("Action")
			)}" style="width: auto" ${disabled}>${options}</select>
			<input type="text" class="form-control input-xs" data-field="target_account" aria-label="${esc(
				__("Target Account")
			)}" placeholder="${esc(__("Target account: type a number or name"))}" value="${esc(
		row.target_account || ""
	)}" style="flex: 1; min-width: 240px" ${disabled}>
		</div>
	</div>`;
}

// a row's warning in the reader's language: the server translates the stored English text on load
function row_warning(frm, row) {
	const translated = (frm.doc.__onload || {}).warnings || {};
	return translated[row.name] || row.warning || "";
}

// the table (and the opened row) show the warning in the reader's language too. Frappe calls a
// formatter set on the doctype's docfield for every display of the field (`frappe.format`); the
// stored value stays English, so grouping and confirming are not affected.
function set_warning_formatter() {
	const df = frappe.meta.get_docfield("Chart of Accounts Switch Account", "warning");
	if (!df || df.formatter) {
		return;
	}
	df.formatter = (value, field, options, row) => {
		const parent = row && row.parent && locals["Chart of Accounts Switch"]?.[row.parent];
		const translated = parent && ((parent.__onload || {}).warnings || {})[row.name];
		// the grid passes the value already escaped; the translation comes unescaped from the server
		return frappe.form.formatters.SmallText(
			translated ? frappe.utils.escape_html(translated) : value,
			field,
			options,
			row
		);
	};
}

// what the row says and what the person has to do with it
function row_instruction(frm, row) {
	const warning = row_warning(frm, row);
	const target = row.target_account || __("a target account");
	const decision =
		row.action === "Map to Target"
			? __("Map to {0}", [target])
			: row.action
			? __(row.action)
			: "";
	if (row.confirmed && row.action) {
		return {
			tone: "green",
			text: `${__("Confirmed: {0}.", [decision])} ${warning}`.trim(),
		};
	}
	if (warning) {
		return {
			tone: "yellow",
			text: `${warning} ${__("Check it, then confirm the row or change the decision.")}`,
		};
	}
	if (!row.action) {
		return {
			tone: "orange",
			text: __("No proposal: pick Map to Target and a target account, or Keep."),
		};
	}
	if (row.proposal === "Personenkonto" && row.action === "Keep") {
		return {
			tone: "blue",
			text: `${__("Personenkonto: stays as it is (Keep).")} ${__(
				"Confirm it or change it."
			)}`,
		};
	}
	const source = row.proposal ? `${__(row.proposal)}: ` : "";
	return { tone: "blue", text: `${source}${decision}. ${__("Confirm it or change it.")}` };
}

// updates the parts of a card that follow its row, without touching the field being edited
function update_card(frm, $card, row) {
	const { tone, text } = row_instruction(frm, row);
	$card.find("[data-instruction]").attr("style", `${INSTRUCTION_STYLE} ${TONES[tone]}`);
	$card.find("[data-instruction]").text(text);
	$card.find('[data-field="action"]').val(row.action || "");
	const editable = ["Draft", "Failed"].includes(frm.doc.status);
	// an open row is confirmed with the button; a confirmed one (shown under All) can be reopened
	$card
		.find("[data-confirm]")
		.text(row.confirmed ? __("Reopen") : __("Confirm"))
		.toggleClass("btn-primary", !row.confirmed)
		.toggleClass("btn-default", Boolean(row.confirmed))
		.prop("disabled", !editable || (!row.confirmed && !row.action))
		.attr("title", !row.confirmed && !row.action ? __("Pick a decision first.") : "");
	const $target = $card.find('[data-field="target_account"]');
	if (!$target.is(":focus")) {
		$target.val(row.target_account || "");
	}
	$target.toggle(row.action === "Map to Target");
	$card.css("border-left", `3px solid var(--${tone === "green" ? "green" : tone}-500)`);
}

function bind_decision_list(frm, $list) {
	const cdt = "Chart of Accounts Switch Account";
	const row_of = (el) => locals[cdt][$(el).closest("[data-row]").attr("data-row")];
	const after_change = (row) => {
		update_card(frm, $list.find(`[data-row="${row.name}"]`), row);
		refresh_undo_buttons(frm, $list);
		render_wizard(frm);
	};
	$list.find("[data-row]").each(function () {
		update_card(frm, $(this), locals[cdt][this.getAttribute("data-row")]);
	});
	refresh_undo_buttons(frm, $list);
	$list
		.on("change", '[data-field="action"]', function () {
			const row = row_of(this);
			frappe.model
				.set_value(cdt, row.name, "action", this.value)
				.then(() => after_change(row));
		})
		.on("click", "[data-confirm]", function () {
			const row = row_of(this);
			if (row.confirmed) {
				frappe.model
					.set_value(cdt, row.name, "confirmed", 0)
					.then(() => after_change(row));
				return;
			}
			const $card = $(this).closest("[data-row]");
			// the focus goes to the next card's button, so Enter or a click on the same spot
			// handles the next row
			const $next = $card.nextAll("[data-row]").first();
			undo_stack(frm).push(row.name);
			frappe.model.set_value(cdt, row.name, "confirmed", 1).then(() => {
				if (frm.coa_list_state.open_only) {
					$card.remove();
				} else {
					update_card(frm, $card, row);
				}
				refresh_undo_buttons(frm, $list);
				render_wizard(frm);
				($next.length
					? $next.find("[data-confirm]")
					: $list.find("[data-undo]").first()
				).trigger("focus");
			});
		})
		.on("click", "[data-undo]", function () {
			const name = undo_stack(frm).pop();
			if (!name || !locals[cdt][name]) {
				return;
			}
			// the row comes back where it was: the list keeps the rows in their order
			frappe.model.set_value(cdt, name, "confirmed", 0).then(() => {
				show_step(frm, frm.wizard_step);
				frm.coa_list.find(`[data-row="${name}"] [data-confirm]`).trigger("focus");
			});
		})
		.on("change", '[data-field="target_account"]', function () {
			// typed without picking a suggestion; the server checks the target on save
			const row = row_of(this);
			if (this.value !== (row.target_account || "")) {
				frappe.model
					.set_value(cdt, row.name, "target_account", this.value)
					.then(() => after_change(row));
			}
		})
		.on("focus", '[data-field="target_account"]', function () {
			setup_target_picker(frm, this, row_of(this), after_change);
		})
		.on("click", "[data-more]", () => {
			frm.coa_list_state.shown += LIST_PAGE;
			show_step(frm, frm.wizard_step);
		})
		.on("click", "[data-open-only]", function () {
			frm.coa_list_state.open_only = this.getAttribute("data-open-only") === "1";
			frm.coa_list_state.shown = LIST_PAGE;
			show_step(frm, frm.wizard_step);
		});
}

// rows confirmed with the button in this step, last one on top; "Undo last" reopens them in turn.
// Kept per step and only while the form is open; a row confirmed otherwise since is skipped.
function undo_stack(frm) {
	frm.coa_undo = frm.coa_undo || {};
	const key = frm.coa_list_state && frm.coa_list_state.key;
	return (frm.coa_undo[key] = frm.coa_undo[key] || []);
}

function last_confirmed(frm) {
	const stack = undo_stack(frm);
	const cdt = "Chart of Accounts Switch Account";
	while (stack.length && !(locals[cdt][stack[stack.length - 1]] || {}).confirmed) {
		stack.pop();
	}
	return stack.length ? locals[cdt][stack[stack.length - 1]] : null;
}

function refresh_undo_buttons(frm, $list) {
	const last = last_confirmed(frm);
	const editable = ["Draft", "Failed"].includes(frm.doc.status);
	$list
		.find("[data-undo]")
		.prop("disabled", !editable || !last)
		.attr("title", last ? __("Reopen {0}", [last.account_number || last.account]) : "");
}

// the same suggestions as the table's Autocomplete: target accounts with the row's root type
function setup_target_picker(frm, input, row, after_change) {
	if (input.coa_picker) {
		return;
	}
	const picker = new Awesomplete(input, {
		minChars: 0,
		maxItems: 30,
		autoFirst: true,
		list: [],
	});
	input.coa_picker = picker;
	const load = frappe.utils.debounce(() => {
		frappe
			.xcall(`${SWITCH_METHOD}.get_target_account_labels`, {
				switch: frm.doc.name,
				txt: input.value,
				root_type: row.root_type,
			})
			.then((labels) => {
				picker.list = labels;
				picker.evaluate();
			});
	}, 250);
	input.addEventListener("input", load);
	input.addEventListener("awesomplete-selectcomplete", () => {
		frappe.model
			.set_value("Chart of Accounts Switch Account", row.name, "target_account", input.value)
			.then(() => after_change(row));
	});
	load();
}

// Unused accounts as one line: what happens to them, without listing a thousand rows
function unused_summary(frm) {
	const rows = (frm.doc.accounts || []).filter((r) => row_step(r) === "unused");
	const count = (action) => rows.filter((r) => r.action === action).length;
	const parts = [
		__("{0} mapped", [count("Map to Target")]),
		__("{0} kept", [count("Keep")]),
		__("{0} removed", [count("Remove")]),
	];
	const undecided = rows.filter((r) => !r.action).length;
	if (undecided) {
		parts.push(__("{0} without a decision (they stay as they are)", [undecided]));
	}
	return `<p><strong>${frappe.utils.escape_html(
		__("{0} unused accounts:", [rows.length])
	)}</strong> ${frappe.utils.escape_html(parts.join(", "))}</p>`;
}

function run_dry_run(frm) {
	const go = () =>
		frappe
			.call({
				method: `${SWITCH_METHOD}.dry_run`,
				args: { name: frm.doc.name },
				freeze: true,
				freeze_message: __("Checking every account..."),
			})
			.then(({ message: plan }) => {
				// the Run step opens only after a dry run of this saved mapping without blockers
				frm.coa_plan = { modified: frm.doc.modified, plan };
				show_step(frm, "dry_run");
			});
	if (frm.is_dirty()) {
		frm.save().then(go);
	} else {
		go();
	}
}

// the fix the dry run offers for "is used elsewhere": keep those unused accounts
function keep_accounts_in_use(frm) {
	frappe
		.xcall(`${SWITCH_METHOD}.keep_accounts_in_use`, { name: frm.doc.name })
		.then((count) => {
			frappe.show_alert({
				message: __("{0} accounts are kept", [count]),
				indicator: "green",
			});
			return frm.reload_doc();
		})
		.then(() => run_dry_run(frm));
}

function render_plan(frm, plan) {
	const esc = frappe.utils.escape_html;
	const c = plan.counts;
	const steps = [
		[__("Groups to create"), c.groups],
		[__("Unused accounts replaced by their target"), c.replace],
		[__("Accounts renumbered"), c.renumber],
		[__("of them via a temporary number"), c.temporary],
		[__("Accounts merged into another"), c.merge],
		[__("Target accounts created empty"), c.create],
		[__("Accounts kept as they are"), c.keep],
		[__("Unused accounts removed"), c.remove],
		...(c.numbers
			? [
					[__("Kept accounts that get the new length"), c.rekey],
					[__("Debtor/Creditor Numbers"), c.party_numbers],
			  ]
			: []),
	];
	const status = c.blockers
		? `<p class="indicator-pill red">${esc(
				__("{0} blockers: the switch cannot run yet.", [c.blockers])
		  )}</p>`
		: `<p class="indicator-pill green">${esc(__("No blockers: the switch can run."))}</p>`;

	// a blocker on a row links to the step the row is in
	const steps_by_key = Object.fromEntries(get_steps(frm).map((s) => [s.key, s.label]));
	const row_of = Object.fromEntries((frm.doc.accounts || []).map((r) => [r.account, r]));
	const list = (items, empty, with_step) =>
		items.length
			? `<table class="table table-bordered table-sm"><thead><tr><th>${esc(
					__("Account")
			  )}</th><th>${esc(__("Reason"))}</th>${
					with_step ? "<th></th>" : ""
			  }</tr></thead><tbody>${items
					.map((i) => {
						const row = row_of[i.account];
						const step = row && row_step(row);
						const link =
							with_step && step
								? `<button type="button" class="btn btn-xs btn-default" data-step="${step}">${esc(
										steps_by_key[step]
								  )}</button>`
								: "";
						return `<tr><td>${esc(i.account)}</td><td>${esc(i.message)}</td>${
							with_step ? `<td>${link}</td>` : ""
						}</tr>`;
					})
					.join("")}</tbody></table>`
			: `<p class="text-muted">${esc(empty)}</p>`;

	const in_use = plan.blockers.filter((b) => b.kind === "in_use").length;
	const fix = in_use
		? `<p><button type="button" class="btn btn-sm btn-default" data-action="keep_in_use">${esc(
				__("Keep the {0} accounts that are used elsewhere", [in_use])
		  )}</button></p>`
		: "";

	const roots = Array.from(
		new Set([...Object.keys(plan.totals.before), ...Object.keys(plan.totals.after)])
	).sort();
	const totals = roots
		.map((root) => {
			const before = plan.totals.before[root] || 0;
			const after = plan.totals.after[root] || 0;
			const same = Math.abs(before - after) < 0.005;
			return `<tr><td>${esc(__(root))}</td><td class="text-right">${format_currency(
				before
			)}</td><td class="text-right">${format_currency(after)}</td><td>${
				same ? "" : `<span class="indicator-pill red">${esc(__("differs"))}</span>`
			}</td></tr>`;
		})
		.join("");

	return `${status}
		${c.blockers ? `<h5>${esc(__("Blockers"))}</h5>${fix}${list(plan.blockers, "", true)}` : ""}
		<h5>${esc(__("Steps"))}</h5>
		<table class="table table-sm">${steps
			.map(
				([label, value]) =>
					`<tr><td>${esc(label)}</td><td class="text-right">${value || 0}</td></tr>`
			)
			.join("")}</table>
		${numbers_table(plan)}
		<h5>${esc(__("Warnings"))}</h5>${list(plan.warnings.slice(0, 100), __("None."), false)}
		<h5>${esc(__("Balance per root type"))}</h5>
		<table class="table table-sm"><thead><tr><th>${esc(
			__("Root Type")
		)}</th><th class="text-right">${esc(
		__("Before the switch")
	)}</th><th class="text-right">${esc(
		__("After the switch")
	)}</th><th></th></tr></thead><tbody>${totals}</tbody></table>
		<p class="text-muted small">${esc(
			__(
				"Renumbering and merging move the ledger entries with the account; amounts do not change."
			)
		)}</p>`;
}

function run_body(frm) {
	const esc = frappe.utils.escape_html;
	if (["Queued", "Running"].includes(frm.doc.status)) {
		return `<p class="indicator-pill blue">${esc(__(frm.doc.status))}</p>`;
	}
	if (frm.doc.status === "Completed") {
		return `<p>${esc(
			__("Completed on {0} by {1}. The log is below.", [
				frappe.datetime.str_to_user(frm.doc.completed_on),
				frm.doc.completed_by,
			])
		)}</p>`;
	}
	if (!dry_run_ok(frm)) {
		return "";
	}
	return `<p>${esc(
		__(
			"The switch renumbers, merges and deletes accounts of {0} in one go. Posted entries move with their accounts; amounts do not change. If anything goes wrong, nothing is changed.",
			[frm.doc.company]
		)
	)}</p><p>${esc(
		__(
			"Afterwards the only way back is a backup. Run it when nobody posts entries; ERPNext refuses while entries were posted in the last 5 minutes."
		)
	)}</p><div class="checkbox"><label><input type="checkbox" data-backup> ${esc(
		__("A current backup of the site was made")
	)}</label></div>`;
}

function run_switch(frm) {
	const confirmed = frm.get_field("overview").$wrapper.find("[data-backup]").prop("checked");
	if (!confirmed) {
		frappe.msgprint(__("Please confirm that a backup of the site was made."));
		return;
	}
	frappe
		.call({
			method: `${SWITCH_METHOD}.run_switch`,
			args: { name: frm.doc.name, backup_confirmed: 1 },
			freeze: true,
			freeze_message: __("Checking the plan..."),
		})
		.then(() => frm.reload_doc());
}

// After the switch: a checklist. The default accounts are checked on the server each time; the
// other two points can't be checked from here, so the person ticks them (kept in this browser).
function after_body(frm) {
	const esc = frappe.utils.escape_html;
	const checks = get_after_checks(frm);
	const open = frm.coa_defaults_open;
	const defaults_state =
		open === undefined || open === null
			? `<span class="text-muted">${esc(__("Checking..."))}</span>`
			: open
			? `<span class="indicator-pill orange">${esc(__("{0} to check", [open]))}</span>`
			: `<span class="indicator-pill green">✓</span>`;
	const item = (state, label, action, action_label) =>
		`<li style="margin-bottom: var(--margin-sm)">${state} ${esc(
			label
		)} <button type="button" class="btn btn-xs btn-default" data-action="${action}" style="margin-left: var(--margin-xs)">${esc(
			action_label
		)}</button></li>`;
	const tick = (key) =>
		`<input type="checkbox" data-check="${key}" ${
			checks[key] ? "checked" : ""
		} aria-label="${esc(__("Done"))}">`;
	return `<ol style="padding-left: var(--padding-lg)">
		${item(
			defaults_state,
			__("Default accounts of the company point to accounts of the new chart."),
			"defaults",
			__("Check Default Accounts")
		)}
		${item(
			tick("refresh"),
			__("DATEV fields of submitted records refreshed."),
			"refresh_fields",
			__("Refresh DATEV Fields")
		)}
		${item(
			tick("compare"),
			__("One month before and one after the switch exported and compared."),
			"open_export",
			__("Open DATEV Export")
		)}
	</ol>`;
}

function after_checks_key(frm) {
	return `coa-switch-after:${frm.doc.name}`;
}

function get_after_checks(frm) {
	try {
		return JSON.parse(localStorage.getItem(after_checks_key(frm))) || {};
	} catch (e) {
		return {};
	}
}

function set_after_check(frm, key, value) {
	const checks = get_after_checks(frm);
	checks[key] = value;
	localStorage.setItem(after_checks_key(frm), JSON.stringify(checks));
}

function load_defaults_check(frm) {
	frm.coa_defaults_open = null; // loading
	frappe
		.xcall(`${SWITCH_METHOD}.get_default_accounts_check`, { name: frm.doc.name })
		.then((rows) => {
			// a default that was empty before stays a matter of setup; count the ones that point
			// to a kept, missing or unfitting account
			frm.coa_defaults_open = rows.filter((r) => !["ok", "empty"].includes(r.status)).length;
			if (frm.wizard_step === "after") {
				render_wizard(frm);
			}
		});
}

// After the switch (GitLab #91): defaults that still point to kept accounts, or are empty,
// get the account of the new chart with the matching account type as a suggestion.
function show_default_accounts(frm) {
	frappe
		.xcall(`${SWITCH_METHOD}.get_default_accounts_check`, { name: frm.doc.name })
		.then((rows) => {
			const esc = frappe.utils.escape_html;
			const labels = {
				ok: __("In the new chart"),
				kept: __("Kept account, not in the new chart"),
				missing: __("Account does not exist"),
				wrong_type: __("Account type does not fit"),
				empty: __("Empty"),
			};
			const open = rows.filter((r) => r.status !== "ok");
			const html = `<table class="table table-sm"><thead><tr>
				<th>${__("Default")}</th><th>${__("Current")}</th><th>${__("Status")}</th><th>${__(
				"Suggestion"
			)}</th></tr></thead><tbody>${rows
				.map(
					(r) =>
						`<tr><td>${esc(r.label)}</td><td>${esc(r.current || "")}</td><td>${
							r.status === "ok"
								? `<span class="indicator-pill green">${labels.ok}</span>`
								: `<span class="indicator-pill orange">${labels[r.status]}</span>`
						}</td><td>${esc(r.suggestion || "")}</td></tr>`
				)
				.join("")}</tbody></table>`;
			const dialog = new frappe.ui.Dialog({
				title: __("Default Accounts of {0}", [frm.doc.company]),
				size: "large",
				fields: [{ fieldtype: "HTML", options: html }],
				primary_action_label: __("Apply Suggestions"),
				primary_action: () => {
					const fieldnames = open.filter((r) => r.suggestion).map((r) => r.fieldname);
					frappe
						.xcall(`${SWITCH_METHOD}.apply_default_suggestions`, {
							name: frm.doc.name,
							fieldnames,
						})
						.then((count) => {
							frappe.show_alert({
								message: __("{0} default accounts set", [count]),
								indicator: "green",
							});
							dialog.hide();
							load_defaults_check(frm);
						});
				},
			});
			if (!open.some((r) => r.suggestion)) {
				dialog.get_primary_btn().hide();
			}
			dialog.show();
		});
}
