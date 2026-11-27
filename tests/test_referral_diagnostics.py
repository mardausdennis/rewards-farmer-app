"""Value-free diagnostics on synthetic pages and the real run-record path."""
import contextlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import accounts
import constants
import main
import referrals
import run_record
from test_referral_figures import DOM
from test_referrals import RUN, Clock, Driver, LINK


SUMMARY = [{"label": "Referrals", "value": "13"}, {"label": "Earned points", "value": "170"}, {"label": "Pending points", "value": "0"}]
MARKERS = ("987654321", "REFERRAL_SECRET_813", "PRIVATE_PERSON_927", "private.marker@example.invalid")
# Reuse the existing non-interacting DOM, adding only diagnostic variants.
DIAGNOSTIC_DOM = DOM.replace("this.hidden=false", "this.hidden=Boolean(attrs.hidden)", 1).replace(
	"matches(s){", "closest(){let n=this;while(n){if(n.hidden||n.attrs['aria-hidden']==='true')return n;n=n.parentElement}return null}\n matches(s){", 1).replace(
	"const otherHeading=new Node('h2',p.secondHeading||'Your friends');", "const otherHeading=new Node('h2',p.secondHeading||'Your friends');if(p.hiddenHeading)otherHeading.hidden=true;", 1).replace(
	"global.document=", "const originalQuery=root.querySelectorAll.bind(root);if(p.nodeLimit)root.querySelectorAll=s=>s==='h2,h3,p,span,div,dt,dd,[aria-label]'?Array(1601).fill(copy):originalQuery(s);\nglobal.document=", 1).replace(
	"querySelector:s=>s==='main'?root:null", "querySelector:s=>s==='main'&&!p.noRoot?root:null", 1)


class ReferralDiagnosticTests(unittest.TestCase):
	# Bound a hung child, not interpreter startup or Windows pipe scheduling.
	DOM_PROCESS_HANG_TIMEOUT = 30

	def dom(self, **values):
		packet = {"script": referrals._SNAPSHOT, "summary": SUMMARY, **values}
		result = subprocess.run([shutil.which("node"), "-e", DIAGNOSTIC_DOM], input=json.dumps(packet), text=True,
			encoding="utf-8", capture_output=True, timeout=self.DOM_PROCESS_HANG_TIMEOUT, env={k: v for k, v in os.environ.items() if k not in ("NODE_OPTIONS", "NODE_PATH")})
		self.assertEqual(result.returncode, 0, result.stderr)
		value = json.loads(result.stdout)
		self.assertEqual(value["effects"], 0)
		return value["result"]

	def read(self, driver):
		with patch.object(run_record, "emit") as emit:
			state = referrals.read_referral_page(driver)
		emit.assert_called_once()
		self.assertEqual(emit.call_args.args, ("referral_figures_diagnostic",))
		return state, emit.call_args.kwargs

	def test_present_figures_have_heading_and_pair_flags_but_no_values(self):
		raw = self.dom()
		state, diagnostic = self.read(Driver(raw=raw))
		self.assertEqual((state.referrals, state.earned_points, state.pending_points), (13, 170, 0))
		self.assertEqual(diagnostic["figures_state"], "read")
		self.assertEqual(diagnostic["headings"], {key: {"present": True, "visible": True} for key in ("referrals", "friends")})
		self.assertEqual(diagnostic["summary"], {key: {"present": True, "visible": True, "next_p_visible": True, "numeric": True} for key in ("referrals", "earned_points", "pending_points")})
		self.assertEqual(diagnostic["rejected"], {"visibility": 0, "area": 2, "parse": 2})
		self.assertIs(diagnostic["root_found"], True)
		self.assertIs(diagnostic["node_limit_exceeded"], False)
		self.assertEqual(diagnostic["location_class"], "referral")

	def test_late_block_stays_unknown_without_wait_retry_or_new_navigation(self):
		clock, driver = Clock(), Driver()
		early, late = self.dom(summary=[]), self.dom()
		def get(url):
			driver.loads.append(url)
			clock.now += .5
		def extract(script):
			driver.scripts.append(script)
			if script == referrals._READY:
				clock.now += .125
				return {"ready": True}
			clock.now += .025
			return early if clock.now < 1 else late
		driver.get, driver.execute_script = get, extract
		with patch.object(referrals, "time", clock):
			state, diagnostic = self.read(driver)
		self.assertTrue(state.link_found)
		self.assertIsNone(state.referrals)
		self.assertEqual((diagnostic["copy_ready_ms"], diagnostic["snapshot_ms"]), (625, 650))
		self.assertEqual(diagnostic["figures_state"], "unknown")
		self.assertFalse(diagnostic["summary"]["referrals"]["present"])
		self.assertEqual(driver.loads, [referrals.TARGET])
		self.assertEqual(driver.scripts, [referrals._READY, referrals._SNAPSHOT])
		self.assertEqual(clock.sleeps, [])
		clock.now = 1
		self.assertEqual(set(driver.execute_script(referrals._SNAPSHOT)["figures"]), {"referrals", "earned_points", "pending_points"})

	def test_missing_heading_records_area_rejection_without_admitting_summary(self):
		state, diagnostic = self.read(Driver(raw=self.dom(secondHeading="Other")))
		self.assertIsNone(state.referrals)
		self.assertEqual(diagnostic["headings"]["friends"], {"present": False, "visible": False})
		self.assertTrue(diagnostic["summary"]["referrals"]["numeric"])
		self.assertGreaterEqual(diagnostic["rejected"]["area"], 3)
		self.assertEqual(diagnostic["figures_state"], "unknown")

	def test_hidden_heading_is_present_but_not_visible(self):
		state, diagnostic = self.read(Driver(raw=self.dom(hiddenHeading=True)))
		self.assertEqual(diagnostic["headings"]["friends"], {"present": True, "visible": False})
		self.assertIsNone(state.referrals)

	def test_hidden_next_p_is_rejected_by_visibility(self):
		state, diagnostic = self.read(Driver(raw=self.dom(summary=[{"label": "Referrals", "value": "13", "attrs": {"hidden": True}}])))
		self.assertIsNone(state.referrals)
		self.assertEqual(diagnostic["summary"]["referrals"], {"present": True, "visible": True, "next_p_visible": False, "numeric": False})
		self.assertGreater(diagnostic["rejected"]["visibility"], 0)

	def test_non_numeric_and_wrong_sibling_are_rejected_by_parse(self):
		for row in ({"label": "Referrals", "value": MARKERS[2]}, {"label": "Referrals", "value": "13", "valueTag": "span"}):
			with self.subTest(variant=row.get("valueTag", "non_numeric")):
				state, diagnostic = self.read(Driver(raw=self.dom(summary=[row])))
				self.assertIsNone(state.referrals)
				self.assertFalse(diagnostic["summary"]["referrals"]["numeric"])
				self.assertGreater(diagnostic["rejected"]["parse"], 0)
				self.assertNotIn(MARKERS[2], json.dumps(diagnostic))

	def test_hidden_label_is_counted_without_observing_its_value(self):
		state, diagnostic = self.read(Driver(raw=self.dom(summary=[], rows=[{"text": "Referrals: 13", "attrs": {"hidden": True}}])))
		self.assertIsNone(state.referrals)
		self.assertGreater(diagnostic["rejected"]["visibility"], 0)

	def test_node_limit_keeps_figures_unknown_and_does_not_scan_unbounded_labels(self):
		state, diagnostic = self.read(Driver(raw=self.dom(nodeLimit=True)))
		self.assertIsNone(state.referrals)
		self.assertIs(diagnostic["node_limit_exceeded"], True)
		self.assertIsNone(diagnostic["summary"]["referrals"]["present"])
		self.assertEqual(diagnostic["figures_state"], "unknown")

	def test_diagnostic_exception_does_not_change_the_original_parser_result(self):
		# Test-only fault injection into the diagnostic block, not the parser.
		script = referrals._SNAPSHOT.replace("if(diag) try{", "if(diag) try{throw Error('diagnostic failed');", 1)
		self.assertNotEqual(script, referrals._SNAPSHOT)
		state, diagnostic = self.read(Driver(raw=self.dom(script=script)))
		self.assertEqual((state.referrals, state.earned_points, state.pending_points), (13, 170, 0))
		self.assertIs(diagnostic["capture_failed"], True)
		self.assertIsNone(diagnostic["summary"]["referrals"]["present"])

	def test_diagnostic_pass_preserves_parser_outputs_across_synthetic_variants(self):
		variants = ({}, {"summary": []}, {"secondHeading": "Other"}, {"hiddenHeading": True},
			{"summary": [{"label": "Referrals", "value": "13", "attrs": {"hidden": True}}]},
			{"summary": [{"label": "Referrals", "value": MARKERS[2]}]},
			{"summary": [{"label": "Referrals", "value": "1"}, {"label": "Referrals", "value": "2"}]},
			{"summary": [], "rows": [{"text": "Total referrals: 4", "attrs": {"aria-label": "Total referrals: 4"}}], "section": "Other"})
		for values in variants:
			with self.subTest(variant=list(values)):
				observed = self.dom(**values)
				without = referrals._SNAPSHOT.replace("const diag=typeof diagnostic==='object'?diagnostic:null;", "const diag=null;", 1)
				self.assertNotEqual(without, referrals._SNAPSHOT)
				original = self.dom(script=without, **values)
				observed.pop("diagnostic");original.pop("diagnostic")
				self.assertEqual(observed, original)

	def test_projection_discards_unknown_keys_codes_strings_counts_and_booleans_as_counts(self):
		raw = {"root_found": MARKERS[2], "headings": {"friends": {"present": MARKERS[2], "visible": True}},
			"summary": {"referrals": {"present": True, "visible": MARKERS[3], "value": MARKERS[0]}, MARKERS[2]: {"present": True}},
			"rejected": {"visibility": True, "area": 1601, "parse": MARKERS[0]}, "node_limit_exceeded": MARKERS[1], "link": LINK}
		state, diagnostic = self.read(Driver(raw={"link": LINK, "diagnostic": raw}))
		self.assertTrue(state.link_found)
		self.assertEqual(diagnostic["rejected"], dict.fromkeys(("visibility", "area", "parse")))
		self.assertIsNone(diagnostic["summary"]["referrals"]["visible"])
		for marker in (*MARKERS, LINK):
			self.assertNotIn(marker, json.dumps(diagnostic))

	def test_actual_main_hook_persists_only_projected_diagnostic_and_old_state_shape(self):
		raw = self.dom(link="https://rewards.bing.com/refer?code=" + MARKERS[1],
			summary=[{"label": "Referrals", "value": MARKERS[0]}, {"label": "Earned points", "value": MARKERS[2]}, {"label": "Pending points", "value": MARKERS[3]}])
		with tempfile.TemporaryDirectory() as folder, contextlib.ExitStack() as stack:
			stack.enter_context(patch.dict(os.environ, {"REWARDS_FARMER_DATA_HOME": folder, "USER_DATA_DIR": str(Path(folder)/"profiles")}))
			stack.enter_context(patch.object(constants, "RUNS_DIR", str(Path(folder)/"runs")))
			recorder = run_record.open_run("scheduled", ["synthetic"], {}, [], run_id=RUN)
			try:
				with run_record.account_context("synthetic"):
					main._record_referrals(Driver(raw=raw), accounts.Account("synthetic", "synthetic", "Default"))
			finally:
				run_record.close_run("ok", 0)
			events = run_record.read_events(recorder.path)
			diagnostic = next(e for e in events if e["type"] == "referral_figures_diagnostic")
			self.assertEqual((diagnostic["run"], diagnostic["account"], diagnostic["v"]), (RUN, "synthetic", 1))
			self.assertEqual(len([e for e in events if e["type"] == "referral_figures_diagnostic"]), 1)
			# Existing referral_state is unchanged and may still hold its documented
			# numeric observations; the new record never copies those values.
			for marker in (*MARKERS, LINK):
				self.assertNotIn(marker, json.dumps(diagnostic))
			info = referrals.get_referral_info("synthetic", directory=folder)
			self.assertEqual((info["referrals"], info["figures_state"]), (987654321, "read"))
			self.assertNotIn("diagnostic", (Path(folder)/"referral.json").read_text())
			for event in events:
				self.assertNotIn(MARKERS[1], json.dumps(event))
				self.assertNotIn(MARKERS[2], json.dumps(event))
				self.assertNotIn(MARKERS[3], json.dumps(event))

	def test_failed_or_redirected_reads_emit_one_value_free_outcome(self):
		for url, kind in (("https://login.live.com/?code="+MARKERS[1], "signed_out"), ("https://other.invalid/"+MARKERS[2], "other")):
			state, diagnostic = self.read(Driver(url=url))
			self.assertFalse(state.link_found)
			self.assertEqual(diagnostic["location_class"], kind)
			self.assertIsNone(diagnostic["snapshot_ms"])
			self.assertEqual(diagnostic["figures_state"], "unknown")
			for marker in MARKERS:self.assertNotIn(marker, json.dumps(diagnostic))
		driver = Driver()
		with patch.object(driver, "get", side_effect=RuntimeError(MARKERS[1])):
			state, diagnostic = self.read(driver)
		self.assertEqual(state.unreadable, "read_failed")
		self.assertEqual(diagnostic["location_class"], "unavailable")

	def test_missing_root_timeout_preserves_wait_budget_and_reports_no_snapshot(self):
		clock, driver = Clock(), Driver()
		raw = self.dom(noRoot=True)
		self.assertIs(raw["diagnostic"]["root_found"], False)
		driver.execute_script = lambda script: {"error": "page_unknown", "reason": "no_main"}
		with patch.object(referrals, "time", clock):
			state, diagnostic = self.read(driver)
		self.assertEqual(clock.now, 15)
		self.assertEqual(state.reason, "no_main")
		self.assertIs(diagnostic["root_found"], False)
		self.assertIsNone(diagnostic["copy_ready_ms"])
		self.assertIsNone(diagnostic["snapshot_ms"])

	def test_diagnostic_write_failure_never_changes_reader_result(self):
		with patch.object(run_record, "emit", side_effect=RuntimeError(MARKERS[1])):
			self.assertEqual(referrals.read_referral_page(Driver()), referrals.ReferralState(LINK, True))
