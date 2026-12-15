frappe.ui.form.on("DATEV Export", {
	onload(frm) {
		// The Belege package is built in the background (GitLab #37); reload when it is done.
		frappe.realtime.off("datev_belege_status");
		frappe.realtime.on("datev_belege_status", (data) => {
			if (data && data.name === frm.doc.name && !frm.is_dirty()) {
				frm.reload_doc();
			}
		});
	},

	refresh(frm) {
		if (frm.doc.master_data_warnings) {
			frm.dashboard.set_headline_alert(
				__(
					"Some Customers or Suppliers have no Debitor/Kreditor number and are missing from the master data files. See Master Data Warnings."
				),
				"orange"
			);
		}

		if (frm.doc.export_file && frm.doc.status === "Generated") {
			frm.add_custom_button(
				__("Buchungsstapel ZIP"),
				() => window.open(frappe.urllib.get_full_url(frm.doc.export_file)),
				__("Download")
			);
		}

		datev.belege.refresh(frm);
	},
});

frappe.provide("datev.belege");

datev.belege.refresh = function (frm) {
	const status = frm.doc.belege_status;
	if (!status) return;

	const files = (frm.doc.belege_files || "").split("\n").filter(Boolean);
	files.forEach((file_url, index) => {
		const label =
			files.length === 1
				? __("Belege ZIP")
				: __("Belege ZIP {0} of {1}", [index + 1, files.length]);
		frm.add_custom_button(
			label,
			() => window.open(frappe.urllib.get_full_url(file_url)),
			__("Download")
		);
	});

	const can_rebuild = (frm.doc.belege || []).some((row) => row.status !== "No PDF");
	if (["Generated", "Failed"].includes(status) && can_rebuild) {
		frm.add_custom_button(__("Rebuild Belege Package"), () => {
			frappe
				.xcall("datev.datev.duo.rebuild_belege_package", { export_name: frm.doc.name })
				.then(() => frm.reload_doc());
		});
	}

	const message = datev.belege.get_alert(frm.doc, files.length);
	if (message) {
		frm.dashboard.set_headline_alert(message.text, message.color);
	}
};

datev.belege.get_alert = function (doc, file_count) {
	if (["Queued", "Generating"].includes(doc.belege_status)) {
		return {
			text: __(
				"The Belege package is being built in the background. This page updates when it is ready."
			),
			color: "blue",
		};
	}
	if (doc.belege_status === "Failed") {
		return {
			text: __("The Belege package failed: {0}", [
				frappe.utils.escape_html(doc.belege_error || ""),
			]),
			color: "red",
		};
	}
	const failed = (doc.belege || []).filter((row) => row.status === "Failed").length;
	if (failed) {
		return {
			text: __(
				"{0} documents could not go into the Belege package, although their bookings in the Buchungsstapel link to them. See Belege Documents, fix the cause and rebuild the package.",
				[failed]
			),
			color: "red",
		};
	}
	if (doc.belege_missing_count) {
		return {
			text: __(
				"{0} documents have no PDF, so DATEV gets no Beleg and no Beleglink for them. Attach the PDFs and create the export again if DATEV should show them.",
				[doc.belege_missing_count]
			),
			color: "orange",
		};
	}
	if (file_count) {
		return {
			text: __(
				"Upload the Belege ZIP with DATEV Belegtransfer before the Steuerberater imports the Buchungsstapel."
			),
			color: "green",
		};
	}
	return null;
};
