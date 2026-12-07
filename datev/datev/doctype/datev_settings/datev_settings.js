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
		}
		set_tax_id_field_options(frm);
	},
});

// Fill DATEV fields on submitted records (GitLab #82). Preview and run are
// background jobs; the dialog asks for the result until the job is done.
const FILL_METHOD = "datev.datev.fill_datev_fields";
const FILL_POLL_MS = 2000;

function open_fill_datev_fields_dialog(frm) {
	const company = frm.doc.name;
	const dialog = new frappe.ui.Dialog({
		title: __("Fill DATEV Fields"),
		size: "large",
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
				label: __("Refresh fields that already have a value"),
				description: __(
					"Needed after accounts were renumbered. A BU-Schlüssel typed on a Journal Entry row is kept."
				),
			},
			{ fieldtype: "HTML", fieldname: "result" },
		],
		primary_action_label: __("Preview"),
		primary_action: (values) => start_fill(0, values),
	});

	let last_preview = null;

	function show(html) {
		dialog.fields_dict.result.$wrapper.html(html);
	}

	function start_fill(apply, values) {
		values = values || dialog.get_values();
		dialog.disable_primary_action();
		show(`<p>${apply ? __("Filling DATEV fields...") : __("Preparing the preview...")}</p>`);
		frappe.call({
			method: `${FILL_METHOD}.start_fill_datev_fields`,
			args: {
				company,
				from_date: values.from_date || null,
				refresh: values.refresh ? 1 : 0,
				apply,
			},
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
				if (result.apply) {
					last_preview = null;
					dialog.set_primary_action(__("Preview"), (values) => start_fill(0, values));
					frappe.show_alert({ message: __("DATEV fields filled."), indicator: "green" });
				} else if (count_records(result)) {
					last_preview = result;
					dialog.set_primary_action(__("Fill Fields"), () =>
						frappe.confirm(
							__("Fill the DATEV fields on {0} records as shown in the preview?", [
								count_records(last_preview),
							]),
							() => start_fill(1)
						)
					);
				}
			},
		});
	}

	dialog.show();
}

function count_records(result) {
	return Object.values(result.doctypes || {}).reduce((total, row) => total + row.records, 0);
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
