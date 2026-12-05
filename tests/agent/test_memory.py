"""Memory 数据结构与持久化测试"""
import json

from agent.memory import Memory, Plan, TaskStatus, TaskStep


class TestPlan:
    def test_get_pending_steps(self):
        s1 = TaskStep(id="s1", description="a", status=TaskStatus.DONE)
        s2 = TaskStep(id="s2", description="b", status=TaskStatus.PENDING)
        s3 = TaskStep(id="s3", description="c", status=TaskStatus.PENDING, depends_on=["s2"])
        plan = Plan(goal="test", steps=[s1, s2, s3], context_summary="")

        pending = plan.get_pending_steps()
        # s2 先于 s3（无依赖的优先）
        assert [s.id for s in pending] == ["s2"]

    def test_mark_failed_cascades_to_dependents(self):
        s1 = TaskStep(id="s1", description="a", status=TaskStatus.RUNNING)
        s2 = TaskStep(id="s2", description="b", depends_on=["s1"])
        s3 = TaskStep(id="s3", description="c")
        plan = Plan(goal="test", steps=[s1, s2, s3], context_summary="")

        s1.status = TaskStatus.FAILED
        plan.mark_dependents_skipped("s1")

        assert s2.status == TaskStatus.SKIPPED
        assert s3.status == TaskStatus.PENDING  # 独立步骤不受影响

    def test_all_done_returns_true_when_all_steps_completed(self):
        s1 = TaskStep(id="s1", description="a", status=TaskStatus.DONE)
        s2 = TaskStep(id="s2", description="b", status=TaskStatus.SKIPPED)
        plan = Plan(goal="test", steps=[s1, s2], context_summary="")
        assert plan.all_done()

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

    def test_get_last_plan_returns_most_recent(self):
        m = Memory()
        plan1 = Plan(goal="first", steps=[], context_summary="")
        plan2 = Plan(goal="second", steps=[], context_summary="")
        m.add_plan(plan1)
        m.add_plan(plan2)
        last = m.get_last_plan()
        assert last is not None
        assert last.goal == "second"

    def test_get_context_window_returns_recent_messages(self):
        m = Memory(max_messages=10)
        m.add_message("user", "问题1")
        m.add_message("assistant", "回答1")
        m.add_message("user", "问题2")

        ctx = m.get_context_window(n=2)
        assert len(ctx) == 2
        assert ctx[0]["content"] == "回答1"
        assert ctx[1]["content"] == "问题2"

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

    def test_default_facts_path_is_in_project_state_dir(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        m = Memory()
        assert m._facts_path == tmp_path / ".stock_robot" / "agent_facts.json"
