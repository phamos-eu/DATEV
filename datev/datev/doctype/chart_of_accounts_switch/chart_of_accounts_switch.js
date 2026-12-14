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
			frm.coa_dry_run = null;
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

function get_steps() {
	return [
		{
			key: "setup",
			label: __("Setup"),
			help: __(
				"Company and target chart. Reload Accounts brings in accounts created since this switch was saved; decisions already taken stay."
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
	return ["setup", ...ROW_STEPS, "review", "dry_run", "run"];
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
	const last = frm.coa_dry_run;
	return Boolean(
		last && !last.blockers && last.modified === frm.doc.modified && !frm.is_dirty()
	);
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
	const with_rows = ROW_STEPS.includes(key);
	frm.toggle_display(["section_break_accounts", "accounts"], with_rows);
	if (with_rows) {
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
	if (frm.doc.status === "Completed") {
		return key === "after"
			? [
					[__("Check Default Accounts"), "defaults", true],
					[__("Refresh DATEV Fields"), "refresh_fields", false],
			  ]
			: [];
	}
	if (frm.is_new() || !["Draft", "Failed"].includes(frm.doc.status)) {
		return [];
	}
	const acceptable = (frm.doc.accounts || []).filter(
		(r) => row_step(r) === key && r.action && !r.confirmed
	).length;
	if (["bookings", "unused"].includes(key) && acceptable) {
		return [[__("Accept all in this step ({0})", [acceptable]), "accept_step", true]];
	}
	return (
		{
			setup: [[__("Reload Accounts"), "reload", false]],
			review: [
				[__("Export to Excel"), "export", false],
				[__("Import from Excel"), "import", false],
			],
			dry_run: [[__("Dry Run"), "dry_run", true]],
			run: [[__("Run Switch"), "run", true]],
		}[key] || []
	);
}

const STEP_ACTIONS = {
	accept_step: (frm) => accept_step(frm, frm.wizard_step),
	reload: (frm) => call_and_reload(frm, "reload_accounts"),
	export: (frm) => export_mapping(frm),
	import: (frm) => import_mapping(frm),
	dry_run: (frm) => show_dry_run(frm),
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
	const steps = get_steps();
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
		count && count.rows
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

	field.$wrapper.html(`
		<nav aria-label="${esc(__("Steps of the switch"))}">${bar}</nav>
		<div style="margin-top: var(--margin-md); padding: var(--padding-md); border: 1px solid var(--border-color); border-radius: var(--border-radius-md)">
			<h5 style="margin-top: 0">${index + 1}. ${esc(step.label)}</h5>
			${status ? `<p><strong>${esc(status)}</strong></p>` : ""}
			<p class="text-muted">${esc(step.help)}</p>
			${progress}
			${gate && next ? `<p class="text-muted small">${esc(__("To go on:"))} ${esc(gate)}</p>` : ""}
			<div style="display: flex; flex-wrap: wrap; justify-content: space-between; gap: var(--margin-sm)">
				<div>${actions}</div>
				<div>${nav}</div>
			</div>
		</div>
		${frm.is_new() ? "" : render_tiles(frm)}`);

	field.$wrapper
		.off("click.coa_wizard")
		.on("click.coa_wizard", "[data-step]", (event) => {
			show_step(frm, $(event.currentTarget).attr("data-step"));
		})
		.on("click.coa_wizard", "[data-action]", (event) => {
			STEP_ACTIONS[$(event.currentTarget).attr("data-action")](frm);
		});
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

function show_dry_run(frm) {
	if (frm.is_dirty()) {
		frappe.msgprint(__("Save the mapping first."));
		return;
	}
	frappe
		.call({
			method: `${SWITCH_METHOD}.dry_run`,
			args: { name: frm.doc.name },
			freeze: true,
			freeze_message: __("Checking every account..."),
		})
		.then(({ message: plan }) => {
			// the Run step opens only after a dry run of this saved mapping without blockers
			frm.coa_dry_run = { modified: frm.doc.modified, blockers: plan.counts.blockers };
			render_wizard(frm);
			const dialog = new frappe.ui.Dialog({
				title: __("Dry Run: what the switch would do"),
				size: "extra-large",
				fields: [{ fieldtype: "HTML", fieldname: "plan" }],
			});
			dialog.fields_dict.plan.$wrapper.html(render_plan(plan));
			dialog.show();
		});
}

function render_plan(plan) {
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
	];
	const status = c.blockers
		? `<p class="indicator-pill red">${__("{0} blockers: the switch cannot run yet.", [
				c.blockers,
		  ])}</p>`
		: `<p class="indicator-pill green">${__("No blockers: the switch can run.")}</p>`;

	const list = (items, empty) =>
		items.length
			? `<table class="table table-bordered table-sm"><thead><tr><th>${__(
					"Account"
			  )}</th><th>${__("Reason")}</th></tr></thead><tbody>${items
					.map((i) => `<tr><td>${esc(i.account)}</td><td>${esc(i.message)}</td></tr>`)
					.join("")}</tbody></table>`
			: `<p class="text-muted">${empty}</p>`;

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
				same ? "" : `<span class="indicator-pill red">${__("differs")}</span>`
			}</td></tr>`;
		})
		.join("");

	return `${status}
		<h5>${__("Steps")}</h5>
		<table class="table table-sm">${steps
			.map(
				([label, value]) =>
					`<tr><td>${esc(label)}</td><td class="text-right">${value}</td></tr>`
			)
			.join("")}</table>
		<h5>${__("Blockers")}</h5>${list(plan.blockers, __("None."))}
		<h5>${__("Warnings")}</h5>${list(plan.warnings.slice(0, 100), __("None."))}
		<h5>${__("Balance per root type")}</h5>
		<table class="table table-sm"><thead><tr><th>${__("Root Type")}</th><th class="text-right">${__(
		"Before the switch"
	)}</th><th class="text-right">${__(
		"After the switch"
	)}</th><th></th></tr></thead><tbody>${totals}</tbody></table>
		<p class="text-muted small">${__(
			"Renumbering and merging move the ledger entries with the account; amounts do not change."
		)}</p>`;
}

function run_switch(frm) {
	if (frm.is_dirty()) {
		frappe.msgprint(__("Save the mapping first."));
		return;
	}
	const dialog = new frappe.ui.Dialog({
		title: __("Run the switch"),
		fields: [
			{
				fieldtype: "HTML",
				options: `<p>${__(
					"The switch renumbers, merges and deletes accounts of {0} in one go. Posted entries move with their accounts; amounts do not change. If anything goes wrong, nothing is changed.",
					[frappe.utils.escape_html(frm.doc.company)]
				)}</p><p>${__(
					"Afterwards the only way back is a backup. Run it when nobody posts entries; ERPNext refuses while entries were posted in the last 5 minutes."
				)}</p>`,
			},
			{
				fieldtype: "Check",
				fieldname: "backup_confirmed",
				label: __("A current backup of the site was made"),
			},
		],
		primary_action_label: __("Run Switch"),
		primary_action: ({ backup_confirmed }) => {
			if (!backup_confirmed) {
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
				.then(() => {
					dialog.hide();
					frm.reload_doc();
				});
		},
	});
	dialog.show();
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
						});
				},
			});
			if (!open.some((r) => r.suggestion)) {
				dialog.get_primary_btn().hide();
			}
			dialog.show();
		});
}
