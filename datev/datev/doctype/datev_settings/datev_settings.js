// Copyright (c) 2019, Frappe Technologies Pvt. Ltd. and contributors
// For license information, please see license.txt

// Text fields that Customer and Supplier both have, custom fields included (GitLab #114).
// Same list as TAX_ID_FIELDTYPES in datev/master_data.py, which checks it on save.
const TAX_ID_FIELDTYPES = ["Data", "Small Text"];

frappe.ui.form.on("DATEV Settings", {
	refresh: function (frm) {
		frm.add_custom_button(__("Open DATEV"), () => frappe.set_route("datev"), "fa fa-table");
		if (!frm.is_new()) {
			frm.add_custom_button(__("Fill DATEV Fields"), () =>
				open_fill_datev_fields_dialog(frm)
			);
			// a completed Chart of Accounts Switch sends the user here to refresh the fields
			if (frappe.route_options && frappe.route_options.refresh_datev_fields) {
				frappe.route_options = null;
				open_fill_datev_fields_dialog(frm, { refresh: 1 });
			}
		}
		if (!frm.is_new()) {
			frm.add_custom_button(__("Switch Chart of Accounts"), () =>
				frappe.new_doc("Chart of Accounts Switch", { company: frm.doc.name })
			);
		}
		if (!frm.is_new() && frm.doc.personenkonto_mode) {
			frm.add_custom_button(__("Assign Personenkonten"), () =>
				open_assign_personenkonten_dialog(frm)
			);
		}
		set_tax_id_field_options(frm);
		set_kost_source_options(frm);
		add_setup_spheres_button(frm);
		lock_account_number_length(frm);
	},

	account_number_length(frm) {
		frm.set_value("personenkonto_length", cint(frm.doc.account_number_length) + 1);
	},

	belege_transfer(frm) {
		add_default_belege_mappings(frm);
	},
});

frappe.ui.form.on("DATEV DUO Document Mapping", {
	document_type(frm, cdt, cdn) {
		frappe.model.set_value(cdt, cdn, "print_format", "");
	},
});

// Belege package (GitLab #36): a starting point when Belege Transfer is switched on.
// Sales Invoices are printed when no PDF is attached; Purchase Invoices need the
// supplier's original PDF. Everything stays editable.
function add_default_belege_mappings(frm) {
	if (!frm.doc.belege_transfer || (frm.doc.duo_document_mappings || []).length) return;

	[
		{
			document_type: "Sales Invoice",
			pdf_source: "Attached PDFs, else Print Format",
			belegkreis: "Rechnungsausgang",
		},
		{
			document_type: "Purchase Invoice",
			pdf_source: "Attached PDFs",
			belegkreis: "Rechnungseingang",
		},
	].forEach((values) => frm.add_child("duo_document_mappings", values));
	frm.refresh_field("duo_document_mappings");
}

// Print Formats of the row's document type only
frappe.ui.form.on("DATEV Settings", "onload", (frm) => {
	frm.set_query("print_format", "duo_document_mappings", (doc, cdt, cdn) => {
		const row = locals[cdt][cdn];
		return { filters: { doc_type: row.document_type, disabled: 0 } };
	});
});

// Once the company has bookings the length only changes together with the accounts (GitLab #95).
// The server refuses the change as well; this only makes it visible.
function lock_account_number_length(frm) {
	const locked = Boolean(frm.doc.__onload && frm.doc.__onload.has_gl_entries);
	frm.set_df_property("account_number_length", "read_only", locked ? 1 : 0);
	if (locked) {
		frm.set_df_property(
			"account_number_length",
			"description",
			__(
				"Locked: {0} already has bookings. Changing the length alone would renumber no account, and the export would mix up Sachkonten and Personenkonten.",
				[frappe.utils.escape_html(frm.doc.client)]
			)
		);
	}
}

// Fill DATEV fields on submitted records (GitLab #82). Preview and run are
// background jobs; the dialog asks for the result until the job is done.
const FILL_METHOD = "datev.datev.fill_datev_fields";
const FILL_POLL_MS = 2000;

function open_fill_datev_fields_dialog(frm, defaults = {}) {
	const company = frm.doc.name;
	const dialog = new frappe.ui.Dialog({
		title: __("Fill DATEV Fields"),
		size: "extra-large",
		fields: [
			{
				fieldtype: "HTML",
				fieldname: "intro",
				options: `<p class="text-muted">${__(
					"Fills the DATEV fields on submitted and cancelled Sales Invoices, Purchase Invoices, Payment Entries and Journal Entries of {0}, from the same sources as a save. Amounts, taxes, GL Entries and the modified date stay as they are.",
					[frappe.utils.escape_html(company)]
				)}</p>`,
			},
			{
				fieldtype: "Date",
				fieldname: "from_date",
				label: __("Posting Date From"),
				description: __("Empty: all records."),
			},
			{
				fieldtype: "Check",
				fieldname: "refresh",
				default: defaults.refresh || 0,
				label: __("Refresh fields that already have a value"),
				description: __(
					"Needed after accounts were renumbered. A BU-Schlüssel typed on a Journal Entry row is kept."
				),
			},
			{ fieldtype: "HTML", fieldname: "result" },
			{
				fieldtype: "Section Break",
				fieldname: "bu_section",
				label: __("BU-Schlüssel per Account Combination"),
				hidden: 1,
			},
			{
				fieldtype: "HTML",
				fieldname: "bu_help",
				options: `<p class="text-muted">${__(
					"Journal Entry income and expense rows with neither a BU-Schlüssel nor an Item Tax Template, grouped by their account and the tax accounts of their entry. A BU-Schlüssel entered here is written to all of these rows; leave it empty to keep them without one. Suggestions come from the Item Tax Templates of the tax accounts."
				)}</p>`,
			},
			fill_table("bu_combinations", [
				{ fieldname: "business_account", label: __("Account"), columns: 3 },
				{ fieldname: "tax_accounts", label: __("Tax Accounts in the Entry"), columns: 3 },
				{ fieldname: "entries", label: __("Entries"), fieldtype: "Int", columns: 1 },
				{ fieldname: "rows", label: __("Rows"), fieldtype: "Int", columns: 1 },
				{
					fieldname: "bu_schlussel",
					label: __("BU-Schlüssel"),
					editable: true,
					columns: 2,
				},
			]),
			{
				fieldtype: "Section Break",
				fieldname: "party_section",
				label: __("Account No per Party"),
				hidden: 1,
			},
			{
				fieldtype: "HTML",
				fieldname: "party_help",
				options: `<p class="text-muted">${__(
					"Customers and Suppliers without a Debitor/Kreditor number. Their Journal Entries get the party account's number in the header Account No, as on save, unless you enter a number here."
				)}</p>`,
			},
			fill_table("header_parties", [
				{ fieldname: "party_type", label: __("Party Type"), columns: 2 },
				{ fieldname: "party", label: __("Party"), columns: 4 },
				{ fieldname: "entries", label: __("Entries"), fieldtype: "Int", columns: 1 },
				{ fieldname: "account_no", label: __("Account No"), editable: true, columns: 3 },
			]),
		],
		primary_action_label: __("Preview"),
		primary_action: () => start_fill(0),
	});

	// The tables are sent once a preview has filled them; before that the
	// server uses its suggested BU-Schlüssel
	let tables_loaded = false;
	let last_preview = null;

	function show(html) {
		dialog.fields_dict.result.$wrapper.html(html);
	}

	function table_rows(fieldname) {
		return (dialog.fields_dict[fieldname].df.data || []).map((row) => {
			const values = {};
			for (const df of dialog.fields_dict[fieldname].df.fields) {
				values[df.fieldname] = row[df.fieldname];
			}
			return values;
		});
	}

	function load_table(fieldname, section, rows) {
		const field = dialog.fields_dict[fieldname];
		field.df.data = rows || [];
		field.grid.refresh();
		dialog.set_df_property(section, "hidden", field.df.data.length ? 0 : 1);
	}

	function start_fill(apply) {
		const values = dialog.get_values(true) || {};
		const args = {
			company,
			from_date: values.from_date || null,
			refresh: values.refresh ? 1 : 0,
			apply,
		};
		if (tables_loaded) {
			args.bu_combinations = table_rows("bu_combinations");
			args.header_parties = table_rows("header_parties");
		}
		dialog.disable_primary_action();
		show(`<p>${apply ? __("Filling DATEV fields...") : __("Preparing the preview...")}</p>`);
		frappe.call({
			method: `${FILL_METHOD}.start_fill_datev_fields`,
			args,
			callback: () => poll(),
			error: () => dialog.enable_primary_action(),
		});
	}

	function poll() {
		frappe.call({
			method: `${FILL_METHOD}.get_fill_datev_fields_result`,
			args: { company },
			callback: (response) => {
				const result = response.message;
				if (!result || result.status === "running") {
					setTimeout(poll, FILL_POLL_MS);
					return;
				}
				dialog.enable_primary_action();
				if (result.status === "failed") {
					show(
						`<p class="text-danger">${__(
							"The job failed. Details are in the Error Log."
						)}</p>`
					);
					return;
				}
				show(render_result(result));
				load_table("bu_combinations", "bu_section", result.bu_combinations);
				load_table("header_parties", "party_section", result.header_parties);
				tables_loaded = true;
				dialog.set_secondary_action_label(__("Preview Again"));
				dialog.set_secondary_action(() => start_fill(0));

				if (result.apply) {
					last_preview = null;
					dialog.set_primary_action(__("Preview"), () => start_fill(0));
					frappe.show_alert({ message: __("DATEV fields filled."), indicator: "green" });
				} else if (count_records(result)) {
					last_preview = result;
					dialog.set_primary_action(__("Fill Fields"), () =>
						frappe.confirm(
							__(
								"Fill the DATEV fields on {0} records as shown in the preview, with the values in the tables?",
								[count_records(last_preview)]
							),
							() => start_fill(1)
						)
					);
				} else {
					dialog.set_primary_action(__("Preview"), () => start_fill(0));
				}
			},
		});
	}

	dialog.show();
}

function fill_table(fieldname, columns) {
	return {
		fieldtype: "Table",
		fieldname,
		cannot_add_rows: true,
		cannot_delete_rows: true,
		in_place_edit: true,
		data: [],
		fields: columns.map((column) => ({
			fieldtype: column.fieldtype || "Data",
			fieldname: column.fieldname,
			label: column.label,
			columns: column.columns,
			in_list_view: 1,
			read_only: column.editable ? 0 : 1,
		})),
	};
}

function count_records(result) {
	return Object.values(result.doctypes || {}).reduce((total, row) => total + row.records, 0);
}

function has_gaps(result) {
	return (result.bu_combinations || []).length || (result.header_parties || []).length;
}

function render_result(result) {
	const rows = Object.entries(result.doctypes || {})
		.map(
			([doctype, row]) => `<tr>
				<td>${__(doctype)}</td>
				<td class="text-right">${row.records}</td>
				<td class="text-right">${row.values}</td>
				<td>${row.samples.map((name) => frappe.utils.escape_html(name)).join(", ")}</td>
			</tr>`
		)
		.join("");
	const heading = result.apply
		? __("Filled")
		: count_records(result)
		? __("Preview: nothing has been changed yet")
		: has_gaps(result)
		? __("Nothing to fill yet. Enter values in the tables below, then preview again.")
		: __("All DATEV fields are already filled.");
	return `<p><b>${heading}</b></p>
		<table class="table table-bordered table-sm">
			<thead><tr>
				<th>${__("Document Type")}</th>
				<th class="text-right">${__("Records")}</th>
				<th class="text-right">${__("Field Values")}</th>
				<th>${__("Examples")}</th>
			</tr></thead>
			<tbody>${rows}</tbody>
		</table>`;
}

// Personenkonten for existing Customers and Suppliers (GitLab #43). Preview
// and run are background jobs; the dialog asks for the result until done.
const ASSIGN_METHOD = "datev.datev.party_account";
const ASSIGN_POLL_MS = 2000;

function open_assign_personenkonten_dialog(frm) {
	const company = frm.doc.name;
	if (frm.is_dirty()) {
		frappe.msgprint(__("Save the DATEV Settings first."));
		return;
	}

	const dialog = new frappe.ui.Dialog({
		title: __("Assign Personenkonten"),
		size: "large",
		fields: [
			{
				fieldtype: "HTML",
				fieldname: "intro",
				options: `<p class="text-muted">${__(
					"Gives every Customer and Supplier of {0} without a Personenkonto the next free number, as on save. Parties that have one stay as they are. Oldest parties first.",
					[frappe.utils.escape_html(company)]
				)}</p>`,
			},
			{
				fieldtype: "Select",
				fieldname: "party_type",
				label: __("Parties"),
				options: [
					{ value: "", label: __("Customers and Suppliers") },
					{ value: "Customer", label: __("Customers") },
					{ value: "Supplier", label: __("Suppliers") },
				],
			},
			{
				fieldtype: "Check",
				fieldname: "only_used",
				label: __("Only parties with bookings in this company"),
				default: 1,
				description: __("Unticked: all enabled Customers and Suppliers."),
			},
			{ fieldtype: "HTML", fieldname: "result" },
		],
		primary_action_label: __("Preview"),
		primary_action: () => start_assign(0),
	});

	function show(html) {
		dialog.fields_dict.result.$wrapper.html(html);
	}

	function start_assign(apply) {
		const values = dialog.get_values(true) || {};
		dialog.disable_primary_action();
		show(
			`<p>${apply ? __("Assigning Personenkonten...") : __("Preparing the preview...")}</p>`
		);
		frappe.call({
			method: `${ASSIGN_METHOD}.start_assign_personenkonten`,
			args: {
				company,
				party_type: values.party_type || null,
				only_used: values.only_used ? 1 : 0,
				apply,
			},
			callback: () => poll(),
			error: () => dialog.enable_primary_action(),
		});
	}

	function poll() {
		frappe.call({
			method: `${ASSIGN_METHOD}.get_assign_personenkonten_result`,
			args: { company },
			callback: (response) => {
				const result = response.message;
				if (!result || result.status === "running") {
					setTimeout(poll, ASSIGN_POLL_MS);
					return;
				}
				dialog.enable_primary_action();
				if (result.status === "failed") {
					show(
						`<p class="text-danger">${__(
							"The job failed. Details are in the Error Log."
						)}</p>`
					);
					return;
				}
				show(render_assign_result(result));
				const pending = result.counts.create + result.counts.copy;
				if (result.apply) {
					dialog.set_primary_action(__("Preview"), () => start_assign(0));
					frappe.show_alert({
						message: __("{0} Personenkonten assigned.", [pending]),
						indicator: "green",
					});
				} else if (pending) {
					dialog.set_primary_action(__("Assign"), () =>
						frappe.confirm(
							__("Assign Personenkonten to {0} parties as shown in the preview?", [
								pending,
							]),
							() => start_assign(1)
						)
					);
				} else {
					dialog.set_primary_action(__("Preview"), () => start_assign(0));
				}
			},
		});
	}

	dialog.show();
}

function render_assign_result(result) {
	const escape = frappe.utils.escape_html;
	const action_labels = {
		create: result.mode === "account" ? __("New account") : __("New number"),
		copy: __("Number of its own account"),
		failed: __("Failed"),
	};
	const counts = result.counts;
	const heading = result.apply
		? __("Assigned: {0} new, {1} copied, {2} failed.", [
				counts.create,
				counts.copy,
				counts.failed,
		  ])
		: counts.create + counts.copy + counts.left
		? __("Preview: nothing has been changed yet. {0} new, {1} copied.", [
				counts.create,
				counts.copy,
		  ])
		: __("All parties already have a Personenkonto.");

	const stopped = (result.stopped || [])
		.map(
			(stop) => `<p class="text-danger">${__(stop.party_type)}: ${escape(stop.message)}<br>
				${stop.parties.map(escape).join(", ")}</p>`
		)
		.join("");

	const rows = (result.rows || [])
		.map(
			(row) => `<tr>
				<td>${__(row.party_type)}</td>
				<td>${escape(row.party)}${
				row.party_name && row.party_name !== row.party
					? ` <span class="text-muted">${escape(row.party_name)}</span>`
					: ""
			}</td>
				<td>${escape(row.number || "")}</td>
				<td>${action_labels[row.action] || ""}${
				row.error ? `<br><span class="text-danger">${escape(row.error)}</span>` : ""
			}</td>
			</tr>`
		)
		.join("");

	return `<p><b>${heading}</b></p>${stopped}${
		rows
			? `<table class="table table-bordered table-sm">
				<thead><tr>
					<th>${__("Party Type")}</th>
					<th>${__("Party")}</th>
					<th>${__("Personenkonto")}</th>
					<th>${__("Action")}</th>
				</tr></thead>
				<tbody>${rows}</tbody>
			</table>`
			: ""
	}`;
}

function set_tax_id_field_options(frm) {
	frappe.model.with_doctype("Customer", () => {
		frappe.model.with_doctype("Supplier", () => {
			const supplier_fields = new Set(
				frappe.meta
					.get_docfields("Supplier")
					.filter((df) => TAX_ID_FIELDTYPES.includes(df.fieldtype))
					.map((df) => df.fieldname)
			);
			const options = frappe.meta
				.get_docfields("Customer")
				.filter(
					(df) =>
						TAX_ID_FIELDTYPES.includes(df.fieldtype) &&
						supplier_fields.has(df.fieldname)
				)
				.map((df) => ({
					value: df.fieldname,
					label: `${__(df.label)} (${df.fieldname})`,
				}));

			for (const fieldname of ["steuernummer_field", "ust_idnr_field"]) {
				// Autocomplete reads df.options only when its input is built
				frm.set_df_property(fieldname, "options", options);
				frm.fields_dict[fieldname].set_data(options);
				frm.refresh_field(fieldname);
			}
		});
	});
}

// KOST1/KOST2 (GitLab #83): Cost Center, Project and the enabled Accounting Dimensions.
// The code table offers only the doctypes chosen as a KOST source.
function set_kost_source_options(frm) {
	frappe.call("datev.datev.kost.get_kost_source_options").then((r) => {
		const options = r.message || [];
		frm.kost_source_doctypes = Object.fromEntries(options.map((o) => [o.value, o.doctype]));
		["kost1_source", "kost2_source"].forEach((fieldname) =>
			frm.set_df_property(
				fieldname,
				"options",
				options.map((o) => ({ value: o.value, label: o.label }))
			)
		);
	});
	frm.set_query("link_doctype", "kost_codes", () => {
		const doctypes = ["kost1_source", "kost2_source"]
			.map((fieldname) => (frm.kost_source_doctypes || {})[frm.doc[fieldname]])
			.filter(Boolean);
		return { filters: { name: ["in", doctypes] } };
	});
}

// SKR42 (GitLab #83): spheres as KOST1, e.g. for a company switched to SKR42 after it was created.
// A new SKR42 company gets them on creation; the button is only shown while KOST is empty.
function add_setup_spheres_button(frm) {
	if (frm.is_new() || frm.doc.kost1_source || frm.doc.kost2_source) return;
	frm.add_custom_button(__("Set Up SKR42 Spheres"), () =>
		frappe.confirm(
			__(
				"Create the DATEV spheres 1–4 and 9, the Accounting Dimension Sphere with Sammelposten as default for {0}, and fill KOST1 from the sphere number?",
				[frappe.utils.escape_html(frm.doc.client)]
			),
			() =>
				frappe
					.call("datev.datev.sphere.setup_spheres", { company: frm.doc.client })
					.then(() => frm.reload_doc())
		)
	);
}
