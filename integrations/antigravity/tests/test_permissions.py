import copy
import unittest

from codex_agy.permissions import HISTORY_TOOL_NAME, history_read_choice


class HistoryPermissionTests(unittest.TestCase):
    def request(self, operation="messages"):
        return {"toolCall":{"name":HISTORY_TOOL_NAME,"kind":"other",
                "rawInput":{"reference":"codex://threads/linked-chat?through=15","operation":operation}},
                "options":[{"kind":"allow_once","optionId":"once"},{"kind":"reject_once","optionId":"no"}]}

    def test_only_read_operations_select_the_exact_one_time_choice(self):
        for operation in ["messages","search","event","status"]:
            self.assertEqual(history_read_choice(self.request(operation)),"once")
        for operation in ["delete","archive","resume","turn.start","approval.respond"]:
            self.assertIsNone(history_read_choice(self.request(operation)))

    def test_tool_identity_and_arguments_cannot_widen_the_exception(self):
        base=self.request()
        mutations=[("name","other_read_tool"),("name",HISTORY_TOOL_NAME+"_write"),("kind","execute")]
        for key,value in mutations:
            request=copy.deepcopy(base);request["toolCall"][key]=value
            self.assertIsNone(history_read_choice(request))
        for args in [{"reference":"file:///tmp/data"},{"reference":"codex://threads/a","CommandLine":"pwd"},
                     {"reference":"codex://threads/a","owner":"someone-else"}]:
            request=copy.deepcopy(base);request["toolCall"]["rawInput"]=args
            self.assertIsNone(history_read_choice(request))
        request=copy.deepcopy(base);request["toolCall"]["args"]={"operation":"delete"}
        self.assertIsNone(history_read_choice(request))

    def test_no_implicit_persistent_or_ambiguous_grant(self):
        for options in [[{"kind":"allow_always","optionId":"always"}],
                        [{"kind":"allow_once","optionId":"same"},{"kind":"reject_once","optionId":"same"}],
                        [{"kind":"allow_once","optionId":"a"},{"kind":"allow_once","optionId":"b"}]]:
            request=self.request();request["options"]=options
            self.assertIsNone(history_read_choice(request))
