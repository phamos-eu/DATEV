// Copyright (c) 2026, phamos GmbH and contributors
// For license information, please see license.txt

/* global datev */
// Customer and Supplier form: Actions → Create Debtor/Creditor Account gives
// the party its Personenkonto as set up in DATEV Settings (GitLab #42).

// Frappe loads this file once per hooked doctype; register the handlers only once.
if (!window.datev?.party_account) {
	frappe.provide("datev.party_account");

	datev.party_account.METHOD = "datev.datev.party_account";
	datev.party_account.get_button_label = function (party_type) {
		return party_type === "Customer"
			? __("Create Debtor Account")
			: __("Create Creditor Account");
	};

	datev.party_account.setup_button = function (frm) {
		if (frm.is_new() || !frm.has_perm("write")) {
			return;
		}

		const docname = frm.doc.name;
		datev.party_account.get_missing_companies(frm).then((companies) => {
			// The user may have moved on to another document meanwhile
			if (frm.doc.name !== docname || !companies.length) {
				return;
			}
			frm.add_custom_button(
				datev.party_account.get_button_label(frm.doctype),
				() => datev.party_account.on_button_click(frm),
				__("Actions")
			);
		});
	};

	datev.party_account.get_missing_companies = function (frm) {
		return frappe.xcall(`${datev.party_account.METHOD}.get_companies_without_personenkonto`, {
			party_type: frm.doctype,
			party: frm.doc.name,
		});
	};

	datev.party_account.on_button_click = async function (frm) {
		if (frm.is_dirty()) {
			// The server saves the stored party and the form reloads, so unsaved
			// edits would be lost. frm.save() resolves even when the save fails.
			await frm.save();
			if (frm.is_dirty()) {
				return;
			}
		}

		// The save may already have created it ("Create Automatically and Require")
		const companies = await datev.party_account.get_missing_companies(frm);
		if (!companies.length) {
			frappe.show_alert({
				message: __("All set-up companies already have a Personenkonto."),
				indicator: "green",
			});
			frm.reload_doc();
			return;
		}

		if (companies.length === 1) {
			datev.party_account.create(frm, companies[0]);
			return;
		}

		const default_company = frappe.defaults.get_user_default("Company");
		frappe.prompt(
			{
				fieldname: "company",
				fieldtype: "Select",
				label: __("Company"),
				options: companies,
				default: companies.includes(default_company) ? default_company : companies[0],
				reqd: 1,
			},
			(values) => datev.party_account.create(frm, values.company),
			datev.party_account.get_button_label(frm.doctype),
			__("Create")
		);
	};

	datev.party_account.create = function (frm, company) {
		frappe.call({
			method: `${datev.party_account.METHOD}.create_personenkonto`,
			args: { party_type: frm.doctype, party: frm.doc.name, company },
			freeze: true,
			freeze_message: __("Creating Personenkonto..."),
			callback: (r) => {
				if (r.exc || !r.message) {
					return;
				}
				frm.reload_doc();
				frappe.show_alert({
					message: __("Personenkonto {0} for {1}", [
						frappe.utils.escape_html(r.message.number),
						frappe.utils.escape_html(company),
					]),
					indicator: "green",
				});
			},
		});
	};

	for (const doctype of ["Customer", "Supplier"]) {
		frappe.ui.form.on(doctype, {
			refresh: (frm) => datev.party_account.setup_button(frm),
		});
	}
}
