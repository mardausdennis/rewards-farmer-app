"""Synthetic failure attribution, without authentication-policy changes."""
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import element_selectors
import rewards_state
import run_record
from selenium.common.exceptions import TimeoutException, WebDriverException
from selenium.webdriver.common.by import By
from fakes import FakeElement
from test_rewards_state import StateDriver

PRIVATE = ("PRIVATE_SENTINEL_831", "private.marker@example.invalid", "987654321", "https://private.invalid/path")


class Clock:
	def __init__(self):
		self.now, self.sleeps = 0.0, []
	def monotonic(self):
		return self.now
	def sleep(self, seconds):
		self.sleeps.append(seconds)
		self.now += seconds


class NavigationDriver:
	def __init__(self, clock, host="login.live.com", *, navigation="returned", navigation_seconds=0):
		self.clock, self.navigation, self.navigation_seconds = clock, navigation, navigation_seconds
		self._current_url = "https://" + host + "/login?private=" + PRIVATE[0]
		self.location_error = None
		self.loads, self.scripts = [], []
	@property
	def current_url(self):
		if self.location_error is not None:
			raise self.location_error
		return self._current_url
	@current_url.setter
	def current_url(self, value):
		self._current_url = value
	def get(self, url):
		self.loads.append(url)
		self.clock.now += self.navigation_seconds
		if self.navigation == "timeout":
			raise TimeoutException(PRIVATE[0])
		if self.navigation == "error":
			raise WebDriverException(PRIVATE[0])
	def execute_script(self, script):
		self.scripts.append(script)
		raise AssertionError("Unrequested document inspection")


class ReaderNavigationDiagnosticTests(unittest.TestCase):
	def observe_failure(self, driver, clock, timeout=30, **kwargs):
		elements = SimpleNamespace(get_points_breakdown_button=lambda: object())
		with patch.object(rewards_state, "time", clock), patch.object(run_record, "current", return_value=object()), patch.object(run_record, "emit") as emit:
			with self.assertRaises(rewards_state._PageStayedBlank) as caught:
				rewards_state._require_earn_page(driver, elements, timeout, **kwargs)
		emit.assert_called_once()
		self.assertEqual(emit.call_args.args, ("reader_navigation_diagnostic",))
		packet = emit.call_args.kwargs
		self.assertEqual(driver.scripts, [])
		self.assertEqual(packet["ready_state"], "not_read")
		for marker in PRIVATE:
			self.assertNotIn(marker, json.dumps(packet))
		return caught.exception.code, packet

	def test_two_readiness_windows_explain_sixty_seconds_without_page_load_timeout(self):
		clock = Clock()
		driver = NavigationDriver(clock)
		code, packet = self.observe_failure(driver, clock)
		self.assertEqual(code, "signed_out")
		self.assertEqual(clock.now, 60)
		self.assertEqual(clock.sleeps, [2] * 30)
		self.assertEqual(driver.loads, [rewards_state.EARN_URL] * 2)
		self.assertEqual(driver.scripts, [])
		self.assertEqual((packet["rule"], packet["host_class"], packet["decision_ms"]), ("non_rewards_host", "login.live.com", 60000))
		self.assertIs(packet["page_load_timeout"], False)
		self.assertEqual([row["readiness_ms"] for row in packet["attempts"]], [30000, 30000])
		self.assertEqual([row["readiness_checks"] for row in packet["attempts"]], [16, 16])
		self.assertEqual(packet["ready_state"], "not_read")

	def test_page_load_timeout_is_separate_from_readiness_time_and_does_not_add_retry(self):
		clock = Clock()
		driver = NavigationDriver(clock, navigation="timeout", navigation_seconds=60)
		code, packet = self.observe_failure(driver, clock)
		self.assertEqual(code, "signed_out")
		self.assertEqual(clock.now, 180)
		self.assertIs(packet["page_load_timeout"], True)
		self.assertEqual([row["navigation_ms"] for row in packet["attempts"]], [60000, 60000])
		self.assertEqual([row["navigation"] for row in packet["attempts"]], ["page_load_timeout"] * 2)
		self.assertEqual([row["readiness_ms"] for row in packet["attempts"]], [30000] * 2)
		self.assertEqual(driver.loads, [rewards_state.EARN_URL] * 2)

	def test_original_guard_accepts_any_non_rewards_host_not_only_known_login_hosts(self):
		for host, expected in (("login.live.com", "login.live.com"), ("login.microsoftonline.com", "login.microsoftonline.com"),
			("account.microsoft.com", "account.microsoft.com"), ("account.live.com", "account.live.com"), ("unexpected.invalid", "other"), ("rewards", "other")):
			with self.subTest(host_class=expected):
				clock = Clock()
				code, packet = self.observe_failure(NavigationDriver(clock, host), clock, timeout=0)
				self.assertEqual(code, "signed_out")
				self.assertEqual(packet["host_class"], expected)
				self.assertEqual(packet["rule"], "non_rewards_host")

	def test_terms_path_takes_precedence_and_empty_or_rewards_host_is_page_blank(self):
		for url, code, rule, host in (("https://login.live.com/consent?private=" + PRIVATE[0], "terms_of_use", "terms_path", "login.live.com"),
			("about:blank", "page_blank", "no_usable_earn_document", "empty"),
			("https://rewards.bing.com/not-earn?private=" + PRIVATE[0], "page_blank", "no_usable_earn_document", "rewards")):
			with self.subTest(reason=code, host_class=host):
				clock = Clock()
				driver = NavigationDriver(clock)
				driver.current_url = url
				actual, packet = self.observe_failure(driver, clock, timeout=0)
				self.assertEqual((actual, packet["rule"], packet["host_class"]), (code, rule, host))

	def test_navigation_error_never_reuses_previous_ready_document(self):
		clock = Clock()
		driver = NavigationDriver(clock, navigation="error", navigation_seconds=1)
		code, packet = self.observe_failure(driver, clock)
		self.assertEqual(code, "signed_out")
		self.assertEqual([row["readiness"] for row in packet["attempts"]], ["not_attempted"] * 2)
		self.assertEqual([row["navigation"] for row in packet["attempts"]], ["error"] * 2)
		self.assertEqual(clock.sleeps, [])

	def test_changed_sample_host_never_reclassifies_the_decision(self):
		clock = Clock()
		driver = NavigationDriver(clock)
		capture = rewards_state._capture_navigation_failure
		def redirected_before_sample(driver, packet):
			driver.current_url = rewards_state.EARN_URL + "?private=" + PRIVATE[0]
			return capture(driver, packet)
		with patch.object(rewards_state, "_capture_navigation_failure", side_effect=redirected_before_sample):
			code, packet = self.observe_failure(driver, clock, timeout=0)
		self.assertEqual(code, "signed_out")
		self.assertEqual(packet["host_class"], "login.live.com")
		self.assertEqual(packet["sampled_host_class"], "rewards")

	def test_success_and_usable_dom_after_timeout_add_no_sample_or_event(self):
		for navigation_timeout in (False, True):
			with self.subTest(navigation_timeout=navigation_timeout):
				driver = StateDriver()
				original = driver.get
				def get(url):
					original(url)
					if navigation_timeout:
						raise TimeoutException(PRIVATE[0])
				driver.get = get
				with patch.object(run_record, "current", return_value=object()), patch.object(run_record, "emit") as emit:
					rewards_state._require_earn_page(driver, element_selectors.ElementSelectionUtils(driver), timeout=0)
				self.assertEqual(driver.loads, [rewards_state.EARN_URL])
				self.assertEqual(driver.scripts, [])
				emit.assert_not_called()

	def test_synthetic_password_or_signin_control_does_not_change_state_reader_host_rule(self):
		driver = StateDriver()
		original = driver.get
		def get(url):
			original(url)
			driver.children[(By.CSS_SELECTOR, 'input[type="password"]')] = [FakeElement(attributes={"type": "password"})]
			driver.children[(By.TAG_NAME, "button")].append(FakeElement(text="Sign in"))
		driver.get = get
		# This classifier accepts the existing ready /earn control; it does not
		# query password inputs or button label lists as the referral reader does.
		with patch.object(run_record, "emit") as emit:
			rewards_state._require_earn_page(driver, element_selectors.ElementSelectionUtils(driver), timeout=0)
		self.assertEqual(driver.scripts, [])
		emit.assert_not_called()

	def test_untrusted_packets_are_strictly_projected_and_attempts_capped(self):
		raw = {"phase": PRIVATE[0], "section": PRIVATE[0], "reader_attempt": True, "reason": PRIVATE[0], "rule": PRIVATE[0],
			"host_class": PRIVATE[3], "decision_ms": True, "final_location_ms": -1, "page_load_timeout": PRIVATE[0],
			"attempts": [{"navigation": PRIVATE[0], "readiness": PRIVATE[0], "navigation_ms": PRIVATE[2], "readiness_checks": True,
				"last_earn_path": PRIVATE[0], "text": PRIVATE[1]}] * 4,
			"sample_status": PRIVATE[0], "sample": {"host_class": PRIVATE[3], "ready_state": PRIVATE[0], "balance": 987654321}}
		packet = rewards_state._navigation_record(raw)
		self.assertEqual(len(packet["attempts"]), 2)
		self.assertIsNone(packet["decision_ms"])
		self.assertIsNone(packet["reader_attempt"])
		self.assertIs(packet["page_load_timeout"], False)
		self.assertEqual(packet["host_class"], "unknown")
		self.assertEqual(packet["ready_state"], "not_read")
		for marker in PRIVATE:
			self.assertNotIn(marker, json.dumps(packet))

	def test_diagnostic_transport_timeout_and_persistence_error_keep_same_failure(self):
		clock = Clock()
		driver = NavigationDriver(clock)
		capture = rewards_state._capture_navigation_failure
		def unavailable_metadata(driver, packet):
			driver.location_error = TimeoutException(PRIVATE[0])
			return capture(driver, packet)
		with patch.object(rewards_state, "_capture_navigation_failure", side_effect=unavailable_metadata):
			code, packet = self.observe_failure(driver, clock, timeout=0)
		self.assertEqual(code, "signed_out")
		self.assertEqual((packet["sample_status"], packet["ready_state"]), ("unavailable", "not_read"))
		driver.location_error = None
		with patch.object(run_record, "current", return_value=object()), patch.object(run_record, "emit", side_effect=RuntimeError(PRIVATE[0])):
			with self.assertRaises(rewards_state._PageStayedBlank) as caught:
				rewards_state._require_earn_page(driver, SimpleNamespace(), 0)
		self.assertEqual(caught.exception.code, "signed_out")

	def test_diagnostic_command_has_one_second_deadline_and_restores_transport(self):
		clock = Clock()
		observed = []
		config = SimpleNamespace(timeout=45)
		connection = SimpleNamespace(request=lambda *args, **kwargs: None)
		def execute(*args):
			observed.append(config.timeout.total)
			return "https://login.live.com/?private=" + PRIVATE[0]
		executor = SimpleNamespace(_client_config=config, _conn=connection, execute=execute)
		class MetadataDriver(NavigationDriver):
			@property
			def current_url(self):
				return executor.execute("getCurrentUrl")
		driver = MetadataDriver(clock)
		driver.command_executor = executor
		# The existing transport limiter calls its supplied clock, so the same
		# injected clock covers setup, command and restoration without sleeping.
		with patch.object(rewards_state, "time", clock), patch.object(run_record, "current", return_value=object()), patch.object(run_record, "emit") as emit:
			rewards_state._capture_navigation_failure(driver, {})
		packet = emit.call_args.kwargs
		self.assertEqual(len(observed), 1)
		self.assertGreater(observed[0], 0)
		self.assertLessEqual(observed[0], 1)
		self.assertEqual(config.timeout, 45)
		self.assertIs(executor.execute, execute)
		self.assertFalse(hasattr(executor, "_balance_deadline"))
		self.assertEqual(packet["sample_status"], "observed")
		self.assertEqual(packet["sampled_host_class"], "login.live.com")
		self.assertEqual(packet["ready_state"], "not_read")
		self.assertEqual(driver.scripts, [])

	def test_real_record_failure_has_rule_timing_and_unavailable_structure_without_private_fields(self):
		clock = Clock()
		driver = NavigationDriver(clock)
		with tempfile.TemporaryDirectory() as folder:
			recorder = run_record.open_run("scheduled", ["synthetic"], {}, [], run_id="20261129T120000Z-f314", directory=folder)
			try:
				with run_record.account_context("synthetic"), patch.object(rewards_state, "time", clock):
					state = rewards_state.read_state(driver, SimpleNamespace(), timeout=30)
				rows = run_record.read_events(recorder.path)
			finally:
				run_record.close_run("skipped", 0)
		self.assertEqual(state.unreadable, "signed_out")
		self.assertEqual(driver.loads, [rewards_state.EARN_URL] * 2)
		self.assertEqual(driver.scripts, [])
		diagnostics = [row for row in rows if row["type"] == "reader_navigation_diagnostic"]
		self.assertEqual(len(diagnostics), 1)
		self.assertEqual((diagnostics[0]["v"], diagnostics[0]["phase"], diagnostics[0]["section"], diagnostics[0]["reader_attempt"]), (1, "before", "initial", 1))
		self.assertEqual(diagnostics[0]["decision_ms"], 60000)
		structure = next(row for row in rows if row["type"] == "reader_structure")
		self.assertEqual((structure["status"], structure["reason"], structure["attempt"], structure["reloaded"]), ("unavailable", "signed_out", 1, False))
		for marker in PRIVATE:
			self.assertNotIn(marker, json.dumps(rows))

	def test_failure_without_active_recorder_performs_no_diagnostic_driver_command(self):
		clock = Clock()
		driver = NavigationDriver(clock)
		with patch.object(run_record, "current", return_value=None), patch.object(run_record, "emit") as emit:
			with self.assertRaises(rewards_state._PageStayedBlank):
				rewards_state._require_earn_page(driver, SimpleNamespace(), timeout=0)
		self.assertEqual(driver.scripts, [])
		emit.assert_not_called()

	def test_webdriver_metadata_only_exports_host_class_without_dom_or_page_script(self):
		for url, expected in (("https://login.live.com/?secret=" + PRIVATE[0], "login.live.com"),
			("https://rewards.bing.com/earn?secret=" + PRIVATE[1], "rewards"), (PRIVATE[3], "other"), ("about:blank", "empty")):
			driver = NavigationDriver(Clock())
			driver.current_url = url
			with patch.object(driver, "execute_script", side_effect=AssertionError("No scripts on failed pages")) as script, \
				patch.object(driver, "find_elements", create=True, side_effect=AssertionError("No stale DOM reads")) as dom, \
				patch.object(run_record, "current", return_value=object()), patch.object(run_record, "emit") as emit:
				rewards_state._capture_navigation_failure(driver, {})
			packet = emit.call_args.kwargs
			self.assertEqual((packet["sample_status"], packet["sampled_host_class"], packet["ready_state"]), ("observed", expected, "not_read"))
			script.assert_not_called()
			dom.assert_not_called()
			for marker in PRIVATE:
				self.assertNotIn(marker, json.dumps(packet))

	def test_untrusted_ready_state_is_never_recorded_as_a_document_observation(self):
		for value in ("complete", "interactive", "loading", PRIVATE[0], None):
			packet = rewards_state._navigation_record({"sample": {"ready_state": value}})
			self.assertEqual(packet["ready_state"], "not_read")
