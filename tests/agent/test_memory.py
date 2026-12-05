"""Memory 数据结构与持久化测试"""
import json

from agent.memory import Memory, Plan


class TestMemory:
    def test_add_message_trims_window(self):
        m = Memory(max_messages=3)
        for i in range(5):
            m.add_message("user", f"msg {i}")

        assert len(m.messages) == 3
        assert m.messages[0]["content"] == "msg 2"
        assert m.messages[-1]["content"] == "msg 4"

    def test_add_message_preserves_store_message_id(self, tmp_path):
        """持久化层返回的消息 ID 应进入 Memory 并返回给实时事件调用方。"""
        class MessageStore:
            def append_message(self, session_id, role, content):
                assert (session_id, role, content) == ("s1", "tool", "工具结果")
                return 37

        memory = Memory(
            facts_path=tmp_path / "facts.json",
            session_id="s1",
            message_store=MessageStore(),
        )

        message_id = memory.add_message("tool", "工具结果")

        assert message_id == 37
        assert memory.messages == [{
            "role": "tool", "content": "工具结果", "message_id": 37,
        }]

    def test_set_fact_stores_and_persists(self, tmp_path):
        facts_file = tmp_path / "facts.json"
        m = Memory(facts_path=facts_file)
        m.set_fact("preferred_style", "growth")
        assert m.facts["preferred_style"] == "growth"
        assert facts_file.exists()

        loaded = json.loads(facts_file.read_text(encoding="utf-8"))
        assert loaded["preferred_style"] == "growth"

    def test_load_facts_from_existing_file(self, tmp_path):
        facts_file = tmp_path / "facts.json"
        facts_file.write_text(
            json.dumps({"preferred_style": "value", "favorite_stocks": ["600519"]}),
            encoding="utf-8",
        )
        m = Memory(facts_path=facts_file)
        assert m.facts["preferred_style"] == "value"
        assert m.facts["favorite_stocks"] == ["600519"]

    def test_clear_session_resets_messages_and_plans_only(self, tmp_path):
        facts_file = tmp_path / "facts.json"
        m = Memory(facts_path=facts_file)
        m.add_message("user", "test")
        plan = Plan(goal="test", steps=[], context_summary="")
        m.add_plan(plan)
        m.set_fact("key", "value")

        m.clear_session()
        assert m.messages == []
        assert m.plan_history == []
        assert m.facts == {"key": "value"}  # facts 保留
