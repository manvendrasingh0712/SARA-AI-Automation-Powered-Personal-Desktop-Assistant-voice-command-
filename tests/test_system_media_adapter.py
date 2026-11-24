"""Unit tests for sara.core.conversation.system_media."""
import unittest

from sara.core.conversation.context import ContextManager
from sara.core.conversation.contracts import (
    ActionContract,
    ExecutionOutcome,
    ExecutionStatus,
)
from sara.core.conversation.system_media import (
    SYSTEM_MEDIA_CAPABILITIES,
    capability_for_intent,
    resolve_control_command,
)


class SystemMediaAdapterTests(unittest.TestCase):
    def setUp(self):
        self.manager = ContextManager()

    def test_capabilities_table_registers_all_system_media_intents(self):
        for intent in (
            "set_volume",
            "mute",
            "unmute",
            "set_brightness",
            "increase_brightness",
            "decrease_brightness",
            "play_pause_media",
            "next_track",
            "previous_track",
            "stop_media",
        ):
            self.assertIn(intent, SYSTEM_MEDIA_CAPABILITIES)
            cap = capability_for_intent(intent)
            self.assertIsNotNone(cap, f"Missing capability for {intent}")
            self.assertEqual(cap.intent, intent)
            self.assertIn(cap.domain, {"audio", "display", "media"})

    def test_volume_explicit_percentage(self):
        proposal = resolve_control_command("set volume to 65%", "set_volume", None, self.manager)
        self.assertIsNotNone(proposal)
        self.assertEqual(proposal.intent, "set_volume")
        self.assertEqual(proposal.domain, "audio")
        self.assertEqual(proposal.operation, "set")
        self.assertEqual(proposal.parameters.get("level"), 65)

    def test_brightness_explicit_percentage(self):
        proposal = resolve_control_command("set brightness to 80%", "set_brightness", None, self.manager)
        self.assertIsNotNone(proposal)
        self.assertEqual(proposal.intent, "set_brightness")
        self.assertEqual(proposal.domain, "display")
        self.assertEqual(proposal.operation, "set")
        self.assertEqual(proposal.parameters.get("level"), 80)

    def test_hinglish_volume_decrease(self):
        proposal = resolve_control_command("awaaz thodi kam karo", "chat", None, self.manager)
        self.assertIsNotNone(proposal)
        self.assertEqual(proposal.intent, "set_volume")
        self.assertEqual(proposal.operation, "decrease")
        self.assertEqual(proposal.parameters.get("delta"), -5)

    def test_hinglish_brightness_increase(self):
        proposal = resolve_control_command("roshni thodi badhao", "chat", None, self.manager)
        self.assertIsNotNone(proposal)
        self.assertEqual(proposal.intent, "increase_brightness")
        self.assertEqual(proposal.operation, "increase")
        self.assertEqual(proposal.parameters.get("delta"), 5)

    def test_unsupported_media_speed_reports_unsupported_message(self):
        proposal = resolve_control_command("play this song faster", "chat", None, self.manager)
        self.assertIsNotNone(proposal)
        self.assertIsNotNone(proposal.unsupported_message)
        self.assertIn("speed", proposal.unsupported_message.lower())

    def test_unsupported_media_seek_reports_unsupported_message(self):
        proposal = resolve_control_command("skip ahead 30 seconds in the track", "chat", None, self.manager)
        self.assertIsNotNone(proposal)
        self.assertIsNotNone(proposal.unsupported_message)
        self.assertIn("seeking", proposal.unsupported_message.lower())

    def test_followup_adjustment_with_prior_successful_target(self):
        action = ActionContract(
            session_id=self.manager.session_id,
            turn_id="1",
            intent="set_volume",
            domain="audio",
            target="system_volume",
            operation="set",
            validated_parameters={"level": 50},
            status=ExecutionStatus.SUCCEEDED,
            created_at=1000.0,
            modification_capabilities=("set", "increase", "decrease"),
        )
        action_id = self.manager.begin_action(action)
        self.manager.finish_action(
            action_id,
            ExecutionOutcome(
                ExecutionStatus.SUCCEEDED,
                establishes_context=True,
                previous_values={"level": 50},
                resulting_values={"level": 50},
            ),
        )

        proposal = resolve_control_command("a little louder", "chat", None, self.manager)
        self.assertIsNotNone(proposal)
        self.assertEqual(proposal.intent, "set_volume")
        self.assertEqual(proposal.operation, "increase")
        self.assertEqual(proposal.parameters.get("delta"), 5)


if __name__ == "__main__":
    unittest.main()
