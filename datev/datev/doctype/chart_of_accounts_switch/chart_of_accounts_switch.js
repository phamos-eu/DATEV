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
		render_overview(frm);
		if (["Queued", "Running"].includes(frm.doc.status)) {
			frm.dashboard.set_headline(
				__("The switch is running in the background. This page reloads by itself.")
			);
			setTimeout(() => frm.reload_doc(), 10000);
		}
		if (frm.doc.status === "Failed") {
			frm.dashboard.set_headline(
				__(
					"The last run failed and was rolled back; nothing was changed. See the log, adjust the mapping and run again."
				)
			);
		}
		if (frm.doc.status === "Completed") {
			frm.add_custom_button(__("Check Default Accounts"), () => show_default_accounts(frm));
			frm.add_custom_button(__("Refresh DATEV Fields"), () => {
				// DATEV Settings opens its Fill DATEV Fields dialog with "refresh" ticked
				frappe.route_options = { refresh_datev_fields: 1 };
				frappe.set_route("Form", "DATEV Settings", frm.doc.company);
			});
			frm.dashboard.set_headline(
				__(
					"The switch is done. Next: check the default accounts, then refresh the DATEV fields of submitted records."
				)
			);
		}
		if (frm.is_new() || !["Draft", "Failed"].includes(frm.doc.status)) {
			return;
		}
		const group = __("Mapping");
		frm.add_custom_button(__("Accept Proposals"), () => accept_proposals(frm), group);
		frm.add_custom_button(
			__("Reload Accounts"),
			() => call_and_reload(frm, "reload_accounts"),
			group
		);
		frm.add_custom_button(__("Export to Excel"), () => export_mapping(frm), group);
		frm.add_custom_button(__("Import from Excel"), () => import_mapping(frm), group);
		frm.add_custom_button(__("Dry Run"), () => show_dry_run(frm));
		frm.add_custom_button(__("Run Switch"), () => run_switch(frm)).addClass("btn-primary");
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
		render_overview(frm);
	},
});

function mark_manual(frm, cdt, cdn) {
	const row = locals[cdt][cdn];
	frappe.model.set_value(cdt, cdn, { proposal: "Manual", confirmed: row.action ? 1 : 0 });
	render_overview(frm);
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

function render_overview(frm) {
	const field = frm.get_field("overview");
	if (frm.is_new()) {
		field.$wrapper.html(
			`<p class="text-muted">${__(
				"Pick the company and the target chart, then save. The accounts are loaded with a proposal for each."
			)}</p>`
		);
		return;
	}
	const rows = frm.doc.accounts || [];
	const count = (test) => rows.filter(test).length;
	const tiles = [
		[__("Ledger Accounts"), rows.length, ""],
		[
			__("Need a decision"),
			count((r) => r.gl_entries && !(r.action && r.confirmed)),
			"orange",
		],
		[
			__("Proposals to check"),
			count((r) => r.action && r.proposal && r.proposal !== "Manual" && !r.confirmed),
			"blue",
		],
		[__("Warnings"), count((r) => r.warning), "yellow"],
		[__("Map to Target"), count((r) => r.action === "Map to Target"), ""],
		[__("Keep"), count((r) => r.action === "Keep"), ""],
		[__("Remove"), count((r) => r.action === "Remove"), ""],
	];
	const html = tiles
		.map(
			([label, value, color]) => `
			<div class="col-sm-3 col-6" style="margin-bottom: var(--margin-md)">
				<div class="text-muted small">${frappe.utils.escape_html(label)}</div>
				<div class="h4 ${color && value ? `indicator-pill ${color}` : ""}">${value}</div>
			</div>`
		)
		.join("");
	field.$wrapper.html(`<div class="row">${html}</div>
		<p class="text-muted small">${__(
			"Filter the table with the row above its header, for example Confirmed = No. Every account with ledger entries needs a confirmed decision."
		)}</p>`);
}

function accept_proposals(frm) {
	frappe.confirm(
		__("Confirm every proposal that is not confirmed yet? Check the warnings first."),
		() =>
			frappe
				.xcall(`${SWITCH_METHOD}.accept_proposals`, { name: frm.doc.name })
				.then((count) => {
					frappe.show_alert({
						message: __("{0} proposals confirmed", [count]),
						indicator: "green",
					});
					frm.reload_doc();
				})
	);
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
