app_name = "datev"
app_title = "DATEV"
app_publisher = "phamos GmbH"
app_description = "DATEV Buchungsstapel export for ERPNext"
app_email = "info@phamos.eu"
app_license = "gpl-3.0"

# Apps
# ------------------

required_apps = ["frappe/erpnext"]

# Custom fields on ERPNext doctypes that hold the DATEV account numbers and BU-Schlüssel.
fixtures = [{"dt": "Custom Field", "filters": [["module", "=", "DATEV"]]}]

# Each item in the list will be shown as an app in the apps page
# add_to_apps_screen = [
# 	{
# 		"name": "datev",
# 		"logo": "/assets/datev/logo.png",
# 		"title": "DATEV",
# 		"route": "/datev",
# 		"has_permission": "datev.api.permission.has_app_permission"
# 	}
# ]

# Includes in <head>
# ------------------

# include js, css files in header of desk.html
# app_include_css = "/assets/datev/css/datev.css"
# app_include_js = "/assets/datev/js/datev.js"

# include js, css files in header of web template
# web_include_css = "/assets/datev/css/datev.css"
# web_include_js = "/assets/datev/js/datev.js"

# include custom scss in every website theme (without file extension ".scss")
# website_theme_scss = "datev/public/scss/website"

# include js, css files in header of web form
# webform_include_js = {"doctype": "public/js/doctype.js"}
# webform_include_css = {"doctype": "public/css/doctype.css"}

# include js in page
# page_js = {"page" : "public/js/file.js"}

TAX_CATEGORY_FILTER_JS = "public/js/tax_category_filter.js"
PARTY_ACCOUNT_JS = "public/js/party_account.js"

# include js in doctype views
doctype_js = {
	"Journal Entry": "public/js/journal_entry.js",
	**{
		doctype: TAX_CATEGORY_FILTER_JS
		for doctype in (
			"Quotation",
			"Sales Order",
			"Delivery Note",
			"Sales Invoice",
			"POS Invoice",
			"POS Profile",
			"Customer",
			"Sales Taxes and Charges Template",
			"Supplier Quotation",
			"Purchase Order",
			"Purchase Receipt",
			"Purchase Invoice",
			"Supplier",
			"Purchase Taxes and Charges Template",
			"Tax Rule",
		)
	},
	"Customer": [TAX_CATEGORY_FILTER_JS, PARTY_ACCOUNT_JS],
	"Supplier": [TAX_CATEGORY_FILTER_JS, PARTY_ACCOUNT_JS],
}
# doctype_list_js = {"doctype" : "public/js/doctype_list.js"}
# doctype_tree_js = {"doctype" : "public/js/doctype_tree.js"}
# doctype_calendar_js = {"doctype" : "public/js/doctype_calendar.js"}

# Svg Icons
# ------------------
# include app icons in desk
# app_include_icons = "datev/public/icons.svg"

# Home Pages
# ----------

# application home page (will override Website Settings)
# home_page = "login"

# website user home page (by Role)
# role_home_page = {
# 	"Role": "home_page"
# }

# Generators
# ----------

# automatically create page for each record of this doctype
# website_generators = ["Web Page"]

# automatically load and sync documents of this doctype from downstream apps
# importable_doctypes = [doctype_1]

# Jinja
# ----------

# add methods and filters to jinja environment
# jinja = {
# 	"methods": "datev.utils.jinja_methods",
# 	"filters": "datev.utils.jinja_filters"
# }

# Installation
# ------------

# before_install = "datev.install.before_install"
after_install = "datev.install.after_install"

# Uninstallation
# ------------

# before_uninstall = "datev.uninstall.before_uninstall"
# after_uninstall = "datev.uninstall.after_uninstall"

# Integration Setup
# ------------------
# To set up dependencies/integrations with other apps
# Name of the app being installed is passed as an argument

# before_app_install = "datev.utils.before_app_install"
# after_app_install = "datev.utils.after_app_install"

# Integration Cleanup
# -------------------
# To clean up dependencies/integrations with other apps
# Name of the app being uninstalled is passed as an argument

# before_app_uninstall = "datev.utils.before_app_uninstall"
# after_app_uninstall = "datev.utils.after_app_uninstall"

# Build
# ------------------
# To hook into the build process

# after_build = "datev.build.after_build"

# Desk Notifications
# ------------------
# See frappe.core.notifications.get_notification_config

# notification_config = "datev.notifications.get_notification_config"

# Awesome Bar
# -----------
# Extra search results: list of dicts with label, description, route, index.
# route: ["List", "ToDo"], "/desk/docs/some/page", or "https://example.com"
# awesomebar_search = ["datev.search.awesomebar_results"]

# Permissions
# -----------
# Permissions evaluated in scripted ways

# permission_query_conditions = {
# 	"Event": "frappe.desk.doctype.event.event.get_permission_query_conditions",
# }
#
# has_permission = {
# 	"Event": "frappe.desk.doctype.event.event.has_permission",
# }

# Document Events
# ---------------
# Hook on document methods and events

doc_events = {
	"Payment Entry": {
		"validate": "datev.datev.payment_entry.set_datev_fields",
	},
	"Journal Entry": {
		"validate": "datev.datev.journal_entry.validate_datev_fields",
	},
	"Account": {
		"validate": "datev.datev.account.validate_automatic_account",
	},
	# Personenkonto on save (GitLab #42)
	"Customer": {
		"before_validate": "datev.datev.party_account.ensure_personenkonten",
	},
	"Supplier": {
		"before_validate": "datev.datev.party_account.ensure_personenkonten",
	},
	# Company.on_update creates the accounts; see datev.datev.chart_of_accounts
	"Company": {
		"validate": "datev.datev.chart_of_accounts.install_chart_loader",
		# Sphären for a company on the SKR42 chart (GitLab #83)
		"after_insert": "datev.datev.sphere.setup_spheres_on_company_insert",
	},
}

# Scheduled Tasks
# ---------------

# scheduler_events = {
# 	"all": [
# 		"datev.tasks.all"
# 	],
# 	"daily": [
# 		"datev.tasks.daily"
# 	],
# 	"hourly": [
# 		"datev.tasks.hourly"
# 	],
# 	"weekly": [
# 		"datev.tasks.weekly"
# 	],
# 	"monthly": [
# 		"datev.tasks.monthly"
# 	],
# }

# Testing
# -------

# ERPNext v16 has no before_tests hook; run the tests on a site whose setup wizard is complete.
# before_tests = "datev.install.before_tests"

# Extend DocType Class
# ------------------------------
#
# Specify custom mixins to extend the standard doctype controller.
# extend_doctype_class = {
# 	"Task": "datev.custom.task.CustomTaskMixin"
# }

# Overriding Methods
# ------------------------------
#
# each overriding function accepts a `data` argument;
# generated from the base implementation of the doctype dashboard,
# along with any modifications made in other Frappe apps
# override_doctype_dashboards = {
# 	"Task": "datev.task.get_dashboard_data"
# }

# Charts of accounts shipped with this app (SKR42), listed next to ERPNext's SKR03/SKR04.
# See datev.datev.chart_of_accounts for why ERPNext's methods are replaced.
override_whitelisted_methods = {
	"erpnext.accounts.doctype.account.chart_of_accounts.chart_of_accounts.get_charts_for_country": "datev.datev.chart_of_accounts.get_charts_for_country",
	"erpnext.accounts.doctype.account.chart_of_accounts.chart_of_accounts.get_chart": "datev.datev.chart_of_accounts.get_chart",
}

# exempt linked doctypes from being automatically cancelled
#
# auto_cancel_exempted_doctypes = ["Auto Repeat"]

# Ignore links to specified DocTypes when deleting documents
# -----------------------------------------------------------

# A Chart of Accounts Switch lists every account of the company; its rows must not stop the
# switch from deleting the unused accounts it was told to remove (GitLab #84).
ignore_links_on_delete = ["Chart of Accounts Switch", "Chart of Accounts Switch Account"]

# Request Events
# ----------------
# before_request = ["datev.utils.before_request"]
# after_request = ["datev.utils.after_request"]

# Job Events
# ----------
# before_job = ["datev.utils.before_job"]
# after_job = ["datev.utils.after_job"]

# User Data Protection
# --------------------

# user_data_fields = [
# 	{
# 		"doctype": "{doctype_1}",
# 		"filter_by": "{filter_by}",
# 		"redact_fields": ["{field_1}", "{field_2}"],
# 		"partial": 1,
# 	},
# 	{
# 		"doctype": "{doctype_2}",
# 		"filter_by": "{filter_by}",
# 		"partial": 1,
# 	},
# 	{
# 		"doctype": "{doctype_3}",
# 		"strict": False,
# 	},
# 	{
# 		"doctype": "{doctype_4}"
# 	}
# ]

# Authentication and authorization
# --------------------------------

# auth_hooks = [
# 	"datev.auth.validate"
# ]

# Automatically update python controller files with type annotations for this app.
export_python_type_annotations = True

# default_log_clearing_doctypes = {
# 	"Logging DocType Name": 30  # days to retain logs
# }

# Translation
# ------------
# List of apps whose translatable strings should be excluded from this app's translations.
# ignore_translatable_strings_from = []
