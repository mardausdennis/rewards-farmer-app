"""Exercise cold-model recovery without contacting any model provider."""

import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
import llm_utils


class LocalLlmRequestTests(unittest.TestCase):
	def setUp(self):
		self.env = mock.patch.dict(os.environ, {}, clear=True)
		self.env.start()
		self.addCleanup(self.env.stop)
		self.provider = mock.patch.object(llm_utils, "DEFAULT_LLM_PROVIDER", "local")
		self.provider.start()
		self.addCleanup(self.provider.stop)
		self.post = mock.patch.object(llm_utils.requests, "post", side_effect=AssertionError("Unpatched model request forbidden"))
		self.request = self.post.start()
		self.addCleanup(self.post.stop)

	def _response(self):
		response = mock.Mock()
		response.json.return_value = {"choices": [{"message": {"content": "test query"}}]}
		self.request.side_effect = None
		self.request.return_value = response
		return response

	def test_default_timeout_is_180_seconds_for_cold_local_model(self):
		response = self._response()
		messages = [{"role": "user", "content": "synthetic"}]
		self.assertEqual(llm_utils.get_llm_response(messages), "test query")
		self.assertEqual(self.request.call_args.kwargs["timeout"], 180.0)
		self.assertEqual(self.request.call_args.args[0], "http://localhost:11434/v1/chat/completions")
		self.assertEqual(self.request.call_args.kwargs["json"]["messages"], messages)
		response.raise_for_status.assert_called_once_with()

	def test_explicit_timeout_and_model_still_override_defaults(self):
		self._response()
		os.environ.update(LLM_REQUEST_TIMEOUT_SECONDS="12.5", LOCAL_LLM_MODEL="synthetic-model")
		llm_utils.get_llm_response([])
		self.assertEqual(self.request.call_args.kwargs["timeout"], 12.5)
		self.assertEqual(self.request.call_args.kwargs["json"]["model"], "synthetic-model")


class NonemptyLlmRetryTests(unittest.TestCase):
	def setUp(self):
		self.request_patch = mock.patch.object(llm_utils, "get_llm_response", side_effect=AssertionError("Unpatched model request forbidden"))
		self.request = self.request_patch.start()
		self.addCleanup(self.request_patch.stop)

	def test_failed_call_counts_as_attempt_and_next_response_can_succeed(self):
		self.request.side_effect = [llm_utils.requests.Timeout("synthetic cold load"), "usable query"]
		messages = [{"role": "user", "content": "synthetic"}]
		with self.assertLogs(llm_utils.logger, level="WARNING") as logs:
			self.assertEqual(llm_utils.get_nonempty_llm_response(messages), "usable query")
		self.assertEqual(self.request.call_args_list, [mock.call(messages), mock.call(messages)])
		self.assertIn("attempt 1/5", logs.output[0])

	def test_all_failed_calls_exhaust_budget_and_preserve_last_cause(self):
		errors = [llm_utils.requests.Timeout(f"synthetic failure {index}") for index in range(llm_utils.MAX_EMPTY_RETRIES)]
		self.request.side_effect = errors
		with self.assertLogs(llm_utils.logger, level="WARNING"), self.assertRaises(RuntimeError) as error:
			llm_utils.get_nonempty_llm_response([])
		self.assertEqual(self.request.call_count, llm_utils.MAX_EMPTY_RETRIES)
		self.assertIs(error.exception.__cause__, errors[-1])
		self.assertIn("after 5 attempts", str(error.exception))

	def test_empty_and_failed_calls_share_one_attempt_budget(self):
		last_error = llm_utils.requests.ConnectionError("synthetic connection")
		self.request.side_effect = ["", last_error, " ", "", "\n"]
		with self.assertLogs(llm_utils.logger, level="WARNING"), self.assertRaises(RuntimeError) as error:
			llm_utils.get_nonempty_llm_response([])
		self.assertEqual(self.request.call_count, llm_utils.MAX_EMPTY_RETRIES)
		self.assertIs(error.exception.__cause__, last_error)

	def test_empty_only_responses_stay_bounded_without_an_error_cause(self):
		self.request.side_effect = ["", " ", "\n", "", "\t"]
		with self.assertLogs(llm_utils.logger, level="WARNING"), self.assertRaises(RuntimeError) as error:
			llm_utils.get_nonempty_llm_response([])
		self.assertEqual(self.request.call_count, llm_utils.MAX_EMPTY_RETRIES)
		self.assertIsNone(error.exception.__cause__)

	def test_keyboard_interrupt_is_not_counted_or_swallowed(self):
		self.request.side_effect = KeyboardInterrupt
		with self.assertRaises(KeyboardInterrupt):
			llm_utils.get_nonempty_llm_response([])
		self.request.assert_called_once_with([])

	def test_task_query_falls_back_only_after_failed_attempt_budget(self):
		self.request.side_effect = llm_utils.requests.Timeout("synthetic cold load")
		with self.assertLogs(llm_utils.logger, level="WARNING") as logs:
			self.assertEqual(llm_utils.get_search_query_from_task_description("Search on Bing about northern lights tonight"), "northern lights tonight")
		self.assertEqual(self.request.call_count, llm_utils.MAX_EMPTY_RETRIES)
		self.assertIn("Using fallback search query generator", logs.output[-1])

	def test_related_queries_fall_back_for_remainder_after_failed_attempt_budget(self):
		self.request.side_effect = llm_utils.requests.Timeout("synthetic cold load")
		with mock.patch.object(llm_utils, "get_random_noun", side_effect=["forest", "river", "cloud", "tree"]), self.assertLogs(llm_utils.logger, level="WARNING"):
			self.assertEqual(list(llm_utils.get_related_search_queries("seed", num_queries=2)), ["seed forest river", "seed cloud tree"])
		self.assertEqual(self.request.call_count, llm_utils.MAX_EMPTY_RETRIES)


class PromptsFileTests(unittest.TestCase):
	# Issue #8: prompts.json in the data folder replaces built-in prompts key by key.
	def setUp(self):
		self.folder = tempfile.TemporaryDirectory()
		self.addCleanup(self.folder.cleanup)
		self.path = os.path.join(self.folder.name, llm_utils.PROMPTS_FILE_NAME)
		self.home = mock.patch.object(llm_utils, "DATA_HOME", self.folder.name)
		self.home.start()
		self.addCleanup(self.home.stop)
		self.request_patch = mock.patch.object(llm_utils, "get_llm_response", side_effect=AssertionError("Unpatched model request forbidden"))
		self.request = self.request_patch.start()
		self.addCleanup(self.request_patch.stop)

	def _write(self, text, encoding="utf-8"):
		with open(self.path, "w", encoding=encoding) as stream:
			stream.write(text)

	def test_without_a_file_every_built_in_prompt_is_used_silently(self):
		with self.assertNoLogs(llm_utils.logger, level="WARNING"):
			self.assertEqual(llm_utils.load_prompts(), llm_utils.DEFAULT_PROMPTS)

	def test_keys_in_the_file_replace_only_their_own_prompt(self):
		self._write(json.dumps({"quest_system": "only the query", "search_next": "another one"}))
		with self.assertNoLogs(llm_utils.logger, level="WARNING"):
			prompts = llm_utils.load_prompts()
		self.assertEqual(prompts["quest_system"], "only the query")
		self.assertEqual(prompts["search_next"], "another one")
		for key in ("quest_user", "search_system", "search_user"):
			self.assertEqual(prompts[key], llm_utils.DEFAULT_PROMPTS[key])

	def test_broken_json_falls_back_to_the_built_in_prompts_with_a_warning(self):
		self._write('{"quest_system": "unterminated')
		with self.assertLogs(llm_utils.logger, level="WARNING") as logs:
			self.assertEqual(llm_utils.load_prompts(), llm_utils.DEFAULT_PROMPTS)
		self.assertIn("could not be read", logs.output[0])

	def test_a_file_that_is_not_an_object_falls_back_with_a_warning(self):
		self._write(json.dumps(["quest_system", "text"]))
		with self.assertLogs(llm_utils.logger, level="WARNING") as logs:
			self.assertEqual(llm_utils.load_prompts(), llm_utils.DEFAULT_PROMPTS)
		self.assertIn("one JSON object", logs.output[0])

	def test_blank_or_non_text_values_keep_the_built_in_prompt(self):
		self._write(json.dumps({"quest_system": "   ", "quest_user": 5, "search_system": "custom"}))
		with self.assertLogs(llm_utils.logger, level="WARNING") as logs:
			prompts = llm_utils.load_prompts()
		self.assertEqual(prompts["quest_system"], llm_utils.DEFAULT_PROMPTS["quest_system"])
		self.assertEqual(prompts["quest_user"], llm_utils.DEFAULT_PROMPTS["quest_user"])
		self.assertEqual(prompts["search_system"], "custom")
		self.assertEqual(len(logs.output), 2)

	def test_unknown_keys_are_named_and_ignored(self):
		self._write(json.dumps({"quest_sytem": "typo", "search_user": "word: "}))
		with self.assertLogs(llm_utils.logger, level="WARNING") as logs:
			prompts = llm_utils.load_prompts()
		self.assertEqual(prompts["search_user"], "word: ")
		self.assertEqual(prompts["quest_system"], llm_utils.DEFAULT_PROMPTS["quest_system"])
		self.assertIn("quest_sytem", logs.output[0])

	def test_a_byte_order_mark_from_notepad_is_accepted(self):
		self._write(json.dumps({"quest_user": "task: "}), encoding="utf-8-sig")
		with self.assertNoLogs(llm_utils.logger, level="WARNING"):
			self.assertEqual(llm_utils.load_prompts()["quest_user"], "task: ")

	def test_quest_query_sends_the_prompts_from_the_file(self):
		self._write(json.dumps({"quest_system": "custom system", "quest_user": "task: "}))
		self.request.side_effect = ["custom query"]
		self.assertEqual(llm_utils.get_search_query_from_task_description("Search on Bing for flights"), "custom query")
		self.assertEqual(self.request.call_args.args[0], [{"role": "system", "content": "custom system"}, {"role": "user", "content": "task: Search on Bing for flights"}])

	def test_related_queries_send_the_prompts_from_the_file(self):
		self._write(json.dumps({"search_system": "custom system", "search_user": "word: ", "search_next": "more"}))
		sent = []
		self.request.side_effect = lambda messages: sent.append([dict(message) for message in messages]) or f"query {len(sent)}"
		self.assertEqual(list(llm_utils.get_related_search_queries("seed", num_queries=2)), ["query 1", "query 2"])
		self.assertEqual(sent[0], [{"role": "system", "content": "custom system"}, {"role": "user", "content": "word: seed"}])
		self.assertEqual(sent[1][-1], {"role": "user", "content": "more"})

	def test_without_a_file_the_requests_carry_the_built_in_prompts(self):
		self.request.side_effect = ["built in"]
		llm_utils.get_search_query_from_task_description("Search on Bing for flights")
		self.assertEqual(self.request.call_args.args[0][0]["content"], llm_utils.DEFAULT_SYSTEM_PROMPT_FOR_SEARCH_QUEST)


if __name__ == "__main__":
	unittest.main()
