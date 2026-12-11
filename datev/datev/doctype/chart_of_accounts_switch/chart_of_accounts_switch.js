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
		if (frm.is_new() || frm.doc.status !== "Draft") {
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
		[__("Map"), count((r) => r.action === "Map"), ""],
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
