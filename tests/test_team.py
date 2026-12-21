"""team 任务板与七个工具自检.

覆盖九类行为: 依赖未完成不可 claim、CAS 过期、owner 权限、lead 重派、
依赖成环拒绝、墓碑删除、max_tasks 上限、事件持久化与冷重载、默认关闭;
外加写域重叠警告、任务快照字段与工具层的参数/结果形状.

跑法(在仓库根目录):

    uv run pytest tests/test_team.py -q --no-cov
"""

from __future__ import annotations

import asyncio
import unittest
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import cast
from unittest.mock import patch

from agent.agent import ManualAbort
from agent.entry import EVENT_TYPES, Event
from agent.multiagent import (
    TeamTaskAddTool,
    TeamTaskClaimTool,
    TeamTaskCompleteTool,
    TeamTaskListTool,
    TeamTaskReassignTool,
    TeamTaskReleaseTool,
    TeamTaskReopenTool,
)
from agent.session import SessionStore
from agent.team import (
    MAX_TASKS,
    TaskFailure,
    TeamBoard,
    TeamBoardError,
    TeamClaim,
    TeamErrorReason,
    TeamTask,
    task_event,
    tasks_from_events,
)
from ai.message import JsonValue, TextContent
from ai.tool import Tool, ToolContext, ToolResult
from workspace.tools.registry import ToolRegistry

SCOUT = "lead/scout"
WORKER = "lead/worker"


def add_task(
    board: TeamBoard,
    subject: str = "任务",
    *,
    task_id: str | None = None,
    description: str = "",
    deps: tuple[str, ...] = (),
    write_scopes: tuple[str, ...] = (),
) -> TeamTask:
    return board.add(
        subject=subject,
        description=description,
        deps=deps,
        write_scopes=write_scopes,
        task_id=task_id,
    )


def claimed(board: TeamBoard, task: TeamTask, owner: str = SCOUT) -> TeamClaim:
    return board.claim(task_id=task.id, owner=owner, expected_revision=task.revision)


def completed(board: TeamBoard, task: TeamTask, owner: str = SCOUT) -> TeamTask:
    return board.complete(task_id=task.id, owner=owner, expected_revision=task.revision)


def result_text(result: ToolResult) -> str:
    block = result.content[0]
    assert isinstance(block, TextContent)
    return block.text


def structured(result: ToolResult) -> dict[str, JsonValue]:
    value = result.structured_content
    assert isinstance(value, dict)
    return cast("dict[str, JsonValue]", value)


def structured_text(result: ToolResult, key: str) -> str:
    value = structured(result).get(key)
    assert isinstance(value, str)
    return value


def structured_int(result: ToolResult, key: str) -> int:
    value = structured(result).get(key)
    assert isinstance(value, int) and not isinstance(value, bool)
    return value


def all_tools(board: TeamBoard) -> list[Tool]:
    return [
        TeamTaskAddTool(board),
        TeamTaskClaimTool(board),
        TeamTaskCompleteTool(board),
        TeamTaskReleaseTool(board),
        TeamTaskReopenTool(board),
        TeamTaskReassignTool(board),
        TeamTaskListTool(board),
    ]


def call_tool(tool: Tool, params: dict[str, JsonValue]) -> ToolResult:
    context = ToolContext(cwd=".", signal=ManualAbort())
    return asyncio.run(tool.execute("call_1", params, context))


def add_via_tool(tool: Tool, subject: str) -> tuple[str, int]:
    """用 add 工具建任务并取回自动 id 与 revision."""
    result = call_tool(tool, {"subject": subject})
    assert not result.is_error, result_text(result)
    return structured_text(result, "id"), structured_int(result, "revision")


class TeamTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.tmp = self._tmp.name
        self.path = Path(self.tmp) / "lead.jsonl"
        self.session = SessionStore(self.path, cwd=self.tmp)
        self.board = TeamBoard(session=self.session, enabled=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def add(
        self,
        subject: str = "任务",
        *,
        task_id: str | None = None,
        deps: tuple[str, ...] = (),
        write_scopes: tuple[str, ...] = (),
        description: str = "",
    ) -> TeamTask:
        return add_task(
            self.board,
            subject,
            task_id=task_id,
            description=description,
            deps=deps,
            write_scopes=write_scopes,
        )

    def assert_reason(
        self,
        reason: TeamErrorReason,
        operation: Callable[[], object],
    ) -> TeamBoardError:
        with self.assertRaises(TeamBoardError) as caught:
            operation()
        self.assertEqual(caught.exception.reason, reason)
        return caught.exception

    def team_events(self) -> list[Event]:
        return [event for event in self.session.events() if event.type == "team/task"]


class PlanTest(TeamTestCase):
    def test_plan_edit_execute_restore_and_close(self) -> None:
        board = self.board
        board.plan(
            [
                {"id": "check", "subject": "发布验收", "deps": ["build"]},
                {
                    "id": "code",
                    "parent_id": "build",
                    "subject": "功能",
                    "acceptance": "用例通过",
                    "weight": 3,
                    "priority": 0,
                },
                {"id": "build", "subject": "发布准备"},
                {
                    "id": "doc",
                    "parent_id": "build",
                    "subject": "文档",
                    "blocked_reason": "等待审核",
                },
            ]
        )
        self.assertEqual([e.payload["op"] for e in self.team_events()], ["plan"])
        self.assert_reason("WRONG_STATUS", lambda: board.ready("build"))
        self.assert_reason("WRONG_STATUS", lambda: board.ready("doc"))
        self.assert_reason("DEP_NOT_COMPLETED", lambda: board.ready("check"))
        board.claim(task_id="code", owner=SCOUT, expected_revision=1)
        self.assertEqual([t.id for t in board.list(status="in_progress")], ["code", "build"])
        self.assert_reason(
            "WRONG_STATUS",
            lambda: board.plan([{"id": "code", "expected_revision": 2, "subject": "移动"}]),
        )
        board.complete(task_id="code", owner=SCOUT, expected_revision=2, result="pytest 通过")
        board.plan([{"id": "doc", "expected_revision": 1, "blocked_reason": None}])
        self.assertEqual(board.history()[0]["op"], "unblock")
        board.claim(task_id="doc", owner=SCOUT, expected_revision=2)
        board.complete(task_id="doc", owner=SCOUT, expected_revision=3)
        self.assertEqual(board.ready("check").deps, ("build",))
        board.claim(task_id="check", owner=WORKER, expected_revision=1)
        self.assert_reason(
            "WRONG_STATUS",
            lambda: board.plan([{"id": "other", "subject": "变更", "parent_id": "build"}]),
        )
        board.complete(task_id="check", owner=WORKER, expected_revision=2)
        recovered = TeamBoard(session=SessionStore(self.path, cwd=self.tmp), enabled=True)
        self.assertEqual(recovered.list(status="completed"), board.list())
        self.assertEqual(tasks_from_events(self.team_events()), board.list())
        self.assertEqual(recovered.history(), board.history())
        self.assertEqual(recovered.list()[1].result, "pytest 通过")
        self.assertEqual(recovered.close_all(), ["check", "code", "build", "doc"])
        self.assertEqual(TeamBoard(session=SessionStore(self.path, cwd=self.tmp)).list(), [])

    def test_invalid_batch_never_writes_partial_plan(self) -> None:
        board = self.board
        board.plan([{"id": "a", "subject": "原始目标"}])
        cases: list[dict[str, JsonValue]] = [
            {"weight": True},
            {"priority": 4},
            {"parent_id": "missing"},
            {"status": "completed"},
            {"parent_id": "a", "deps": ["a"]},
            {"deps": ["missing"]},
            {"deps": ["b"]},
        ]
        for invalid in cases:
            with self.subTest(invalid=invalid), self.assertRaises((ValueError, TeamBoardError)):
                board.plan(
                    [
                        {"id": "a", "expected_revision": 1, "subject": "更新"},
                        {"id": "b", "subject": "后续", **invalid},
                    ]
                )
        self.assert_reason(
            "STALE_REVISION",
            lambda: board.plan([{"id": "a", "expected_revision": 2, "remove": True}]),
        )
        self.assertEqual(len(self.team_events()), 1)
        self.assertEqual(board.ready("a").subject, "原始目标")
        board.plan([{"id": "a", "expected_revision": 1, "remove": True}])
        self.assertEqual(board.list(), [])

    def test_legacy_event_keeps_default_plan_fields(self) -> None:
        old = self.add("旧任务")
        event = task_event(old, "add")
        for key in (
            "parent_id",
            "weight",
            "priority",
            "acceptance",
            "blocked_reason",
            "result",
            "attempts",
            "failure",
        ):
            del event.payload[key]
        self.assertEqual(TeamBoard.recover([event]).list(), [old])


class RetryTest(TeamTestCase):
    def test_retry_preserves_prior_failure_and_id_on_reopen(self) -> None:
        board = self.board
        task = board.plan([{"id": "s5", "subject": "验收"}])[0]
        first = claimed(board, task).task
        failure = TaskFailure(
            kind="rate_limit",
            reason="429 TPM",
            worker=SCOUT,
            retry_at=90000,
            provider="a",
            model="b",
        )
        released = board.release(
            task_id="s5", owner=SCOUT, expected_revision=first.revision, failure=failure
        )
        self.assertEqual(released.attempts, 1)
        board = TeamBoard(session=SessionStore(self.path, cwd=self.tmp), enabled=True)
        self.assertTrue(board.has_plan)
        self.assertEqual(board.get("s5"), released)
        with patch("time.time", return_value=89.999):
            self.assert_reason("WRONG_STATUS", lambda: claimed(board, released))
        with patch("time.time", return_value=90):
            retry = claimed(board, released, owner=WORKER).task
        self.assertEqual((retry.id, retry.attempts, retry.failure), ("s5", 2, None))
        completed(board, retry, owner=WORKER)
        recovered = TeamBoard(session=SessionStore(self.path, cwd=self.tmp))
        record = next(row for row in recovered.history() if row["op"] == "release")
        self.assertEqual(record["attempts"], 1)
        self.assertEqual(
            record["failure"],
            {
                "kind": "rate_limit",
                "reason": "429 TPM",
                "worker": SCOUT,
                "retry_at": 90000,
                "provider": "a",
                "model": "b",
            },
        )
        self.assertEqual(recovered.list()[0].attempts, 2)
        self.assertIsNone(recovered.list()[0].failure)

    def test_cooldown_survives_removal_and_shorter_overlapping_limit(self) -> None:
        for until in (8000, 5000):
            task = claimed(self.board, self.add()).task
            failure = TaskFailure(
                kind="rate_limit",
                reason="TPM",
                worker=SCOUT,
                retry_at=until,
                provider="a",
                model="b",
            )
            pending = self.board.release(
                task_id=task.id, owner=SCOUT, expected_revision=task.revision, failure=failure
            )
            self.board.remove_leaf(task.id, pending.revision)
        board = TeamBoard.recover(self.team_events())
        self.assertFalse(board.list())
        self.assertEqual(board.cooldown_until("a", "b"), 8000)
        self.assertEqual(board.cooldown_until("a", "other"), 0)
        self.assertEqual(board.cooldown_until("other", "b"), 0)

    def test_plan_lock_excludes_legacy_add_and_retired_tasks(self) -> None:
        self.add()
        self.assertFalse(self.board.has_plan)
        task = self.board.plan([{"id": "s5", "subject": "验收"}])[0]
        self.assertTrue(self.board.has_plan)
        done = completed(self.board, claimed(self.board, task).task)
        self.assertTrue(self.board.has_plan)
        self.board.remove_leaf(done.id, done.revision)
        self.assertFalse(self.board.has_plan)
        self.assertFalse(TeamBoard.recover(self.team_events()).has_plan)
        self.assertEqual(self.board.history()[0]["op"], "delete")

    def test_remove_leaf_keeps_running_queued_and_referenced_work(self) -> None:
        board = self.board
        board.plan(
            [
                {"id": "root", "subject": "发布"},
                {"id": "a", "subject": "检查", "parent_id": "root"},
                {"id": "b", "subject": "打包", "deps": ["a"]},
                {"id": "c", "subject": "准备"},
            ]
        )
        running = board.claim(task_id="c", owner=SCOUT, expected_revision=1).task
        board.queued["b"] = WORKER
        for ident in ("root", "a", "b", "c"):
            with self.subTest(ident=ident), self.assertRaises(TeamBoardError):
                board.remove_leaf(ident, running.revision if ident == "c" else 1)
        self.assertEqual(len(board.list()), 4)
        board.queued.clear()
        self.assert_reason("STALE_REVISION", lambda: board.remove_leaf("b", 2))
        board.remove_leaf("b", 1)
        board.remove_leaf("a", 1)
        self.assertEqual([task.id for task in board.list()], ["root", "c"])


class AddTest(TeamTestCase):
    def test_add_defaults_and_counts(self) -> None:
        task = self.add("写文档")

        self.assertEqual(task.id, "task-1")
        self.assertEqual(task.subject, "写文档")
        self.assertEqual(task.description, "")
        self.assertEqual(task.status, "pending")
        self.assertIsNone(task.owner)
        self.assertEqual(task.deps, ())
        self.assertEqual(task.write_scopes, ())
        self.assertEqual(task.revision, 1)
        self.assertIs(self.board.get(task.id), task)
        self.assertEqual(self.board.list(), [task])
        self.assertEqual(self.board.active_count, 1)
        self.assertIsNone(self.board.get("missing"))
        self.assertEqual(self.add("第二件").id, "task-2")

    def test_auto_id_skips_explicit_ids(self) -> None:
        self.add("显式", task_id="task-2")
        self.assertEqual(self.add("自动").id, "task-3")

    def test_add_handles_diamond_dependencies(self) -> None:
        self.add("一", task_id="a")
        self.add("二", task_id="b", deps=("a",))
        diamond = self.add("三", task_id="c", deps=("b", "a"))
        self.assertEqual(diamond.deps, ("b", "a"))
        self.assertEqual(self.board.list(status="pending"), self.board.list())

    def test_add_keeps_explicit_fields_and_dedups(self) -> None:
        first = self.add("前置", task_id="setup")
        task = self.add(
            "构建",
            task_id="build",
            description="验收: 构建通过",
            deps=("setup", "setup"),
            write_scopes=(" src/build ", "src/build"),
        )

        self.assertEqual(task.id, "build")
        self.assertEqual(task.description, "验收: 构建通过")
        self.assertEqual(task.deps, ("setup",))
        self.assertEqual(task.write_scopes, ("src/build",))
        self.assertEqual(task.revision, 1)
        self.assertEqual(self.board.list(status="pending"), [first, task])
        self.assertEqual(self.board.list(owner=SCOUT), [])

    def test_add_rejects_blank_subject_and_ids(self) -> None:
        with self.assertRaises(ValueError):
            self.add("   ")
        with self.assertRaises(ValueError):
            self.add("任务", task_id="  ")
        with self.assertRaises(ValueError):
            self.add("任务", deps=("",))

    def test_add_rejects_duplicate_id(self) -> None:
        first = self.add("先来", task_id="same")
        self.assert_reason("DUPLICATE_ID", lambda: self.add("后来", task_id="same"))
        self.assertIs(self.board.get("same"), first)

    def test_add_rejects_unknown_dependency(self) -> None:
        error = self.assert_reason("NOT_FOUND", lambda: self.add("构建", deps=("ghost",)))
        self.assertIn("ghost", str(error))
        self.assertEqual(self.board.list(), [])

    def test_add_rejects_self_dependency(self) -> None:
        self.assert_reason("DEP_CYCLE", lambda: self.add("环", task_id="loop", deps=("loop",)))

    def test_add_requires_enabled_board(self) -> None:
        self.assert_reason("DISABLED", lambda: TeamBoard().add(subject="任务"))

    def test_default_limits(self) -> None:
        self.assertEqual(MAX_TASKS, 256)
        self.assertEqual(self.board.max_tasks, MAX_TASKS)
        with self.assertRaises(ValueError):
            TeamBoard(max_tasks=0)


class DependencyClaimTest(TeamTestCase):
    def test_claim_blocked_until_dependencies_complete(self) -> None:
        setup = self.add("前置", task_id="setup")
        self.add("准备", task_id="first", deps=("setup",))
        build = self.add("构建", task_id="build", deps=("first",))

        error = self.assert_reason(
            "DEP_NOT_COMPLETED",
            lambda: self.board.claim(task_id="build", owner=SCOUT, expected_revision=1),
        )
        self.assertIn("first", str(error))
        self.assertEqual(self.board.get("build"), build)

        claimed(self.board, setup)
        self.assert_reason(
            "DEP_NOT_COMPLETED",
            lambda: self.board.claim(task_id="build", owner=SCOUT, expected_revision=1),
        )
        self.assert_reason(
            "DEP_NOT_COMPLETED",
            lambda: self.board.claim(task_id="first", owner=SCOUT, expected_revision=1),
        )

        completed(self.board, self._current("setup"))
        claimed(self.board, self._current("first"))
        self.assertEqual(completed(self.board, self._current("first")).status, "completed")

        claim = self.board.claim(task_id="build", owner=SCOUT, expected_revision=1)
        self.assertEqual(claim.task.status, "in_progress")
        self.assertEqual(claim.task.owner, SCOUT)
        self.assertEqual(claim.task.revision, 2)

    def _current(self, task_id: str) -> TeamTask:
        task = self.board.get(task_id)
        assert task is not None
        return task

    def test_claim_rejects_non_pending_and_missing(self) -> None:
        task = self.add("任务", task_id="only")
        in_progress = claimed(self.board, task).task
        self.assert_reason(
            "WRONG_STATUS",
            lambda: self.board.claim(
                task_id="only", owner=WORKER, expected_revision=in_progress.revision
            ),
        )
        self.assert_reason(
            "NOT_FOUND",
            lambda: self.board.claim(task_id="ghost", owner=SCOUT, expected_revision=1),
        )

        done = completed(self.board, in_progress)
        self.assert_reason(
            "WRONG_STATUS",
            lambda: self.board.claim(task_id="only", owner=SCOUT, expected_revision=done.revision),
        )

    def test_reassign_waits_for_dependencies_too(self) -> None:
        self.add("前置", task_id="setup")
        build = self.add("构建", task_id="build", deps=("setup",))
        self.assert_reason(
            "DEP_NOT_COMPLETED",
            lambda: self.board.reassign(
                task_id=build.id,
                owner=SCOUT,
                expected_revision=build.revision,
                by="lead",
            ),
        )


class RevisionCasTest(TeamTestCase):
    def test_every_mutation_checks_revision(self) -> None:
        task = self.add("任务", task_id="cas")
        self.assert_reason(
            "STALE_REVISION",
            lambda: self.board.claim(task_id="cas", owner=SCOUT, expected_revision=99),
        )
        claimed_task = claimed(self.board, task).task
        self.assert_reason(
            "STALE_REVISION",
            lambda: self.board.complete(task_id="cas", owner=SCOUT, expected_revision=1),
        )
        self.assert_reason(
            "STALE_REVISION",
            lambda: self.board.release(task_id="cas", owner=SCOUT, expected_revision=1),
        )
        self.assert_reason(
            "STALE_REVISION",
            lambda: self.board.reassign(
                task_id="cas", owner=WORKER, expected_revision=1, by="lead"
            ),
        )
        self.assert_reason(
            "STALE_REVISION", lambda: self.board.delete(task_id="cas", expected_revision=1)
        )
        done = completed(self.board, claimed_task)
        self.assert_reason(
            "STALE_REVISION", lambda: self.board.reopen(task_id="cas", expected_revision=2)
        )
        self.assertEqual(self.board.get("cas"), done)

    def test_revision_is_checked_before_owner_and_mutation(self) -> None:
        task = claimed(self.board, self.add("任务", task_id="order")).task
        error = self.assert_reason(
            "STALE_REVISION",
            lambda: self.board.complete(task_id="order", owner=WORKER, expected_revision=1),
        )
        self.assertEqual(error.reason, "STALE_REVISION")
        self.assertEqual(self.board.get("order"), task)

    def test_revision_advances_by_one_per_change(self) -> None:
        task = self.add("任务", task_id="walk")
        self.assertEqual(task.revision, 1)

        task = claimed(self.board, task, SCOUT).task
        self.assertEqual((task.revision, task.status, task.owner), (2, "in_progress", SCOUT))

        task = completed(self.board, task, SCOUT)
        self.assertEqual((task.revision, task.status), (3, "completed"))

        task = self.board.reopen(task_id=task.id, expected_revision=task.revision)
        self.assertEqual((task.revision, task.status, task.owner), (4, "pending", None))

        task = claimed(self.board, task, WORKER).task
        self.assertEqual((task.revision, task.owner), (5, WORKER))

        task = self.board.release(task_id=task.id, owner=WORKER, expected_revision=5)
        self.assertEqual((task.revision, task.status, task.owner), (6, "pending", None))

        task = self.board.reassign(task_id=task.id, owner=SCOUT, expected_revision=6, by="lead")
        self.assertEqual((task.revision, task.status, task.owner), (7, "in_progress", SCOUT))

        task = self.board.delete(task_id=task.id, expected_revision=7)
        self.assertEqual((task.revision, task.status, task.owner), (8, "retired", None))


class OwnerPermissionTest(TeamTestCase):
    def test_only_owner_completes(self) -> None:
        task = claimed(self.board, self.add("任务", task_id="owned"), SCOUT).task
        error = self.assert_reason(
            "OWNER_ONLY",
            lambda: self.board.complete(task_id="owned", owner=WORKER, expected_revision=2),
        )
        self.assertIn(SCOUT, str(error))
        self.assertEqual(self.board.get("owned"), task)

        self.assertEqual(completed(self.board, task, SCOUT).status, "completed")

    def test_release_requires_owner_and_in_progress(self) -> None:
        task = claimed(self.board, self.add("任务", task_id="rel"), SCOUT).task
        self.assert_reason(
            "OWNER_ONLY",
            lambda: self.board.release(task_id="rel", owner=WORKER, expected_revision=2),
        )
        released = self.board.release(task_id="rel", owner=SCOUT, expected_revision=2)
        self.assertEqual((released.status, released.owner), ("pending", None))

        self.assert_reason(
            "WRONG_STATUS",
            lambda: self.board.release(task_id="rel", owner=SCOUT, expected_revision=3),
        )
        self.assert_reason(
            "WRONG_STATUS",
            lambda: self.board.complete(task_id="rel", owner=SCOUT, expected_revision=3),
        )
        self.assertEqual(self.board.get("rel"), released)
        self.assertEqual(task.status, "in_progress")


class ReassignTest(TeamTestCase):
    def test_only_lead_reassigns(self) -> None:
        task = self.add("任务", task_id="hand")
        self.assert_reason(
            "LEAD_ONLY",
            lambda: self.board.reassign(
                task_id="hand", owner=WORKER, expected_revision=task.revision, by=SCOUT
            ),
        )
        self.assertEqual(self.board.get("hand"), task)

    def test_lead_reassigns_in_progress_task(self) -> None:
        task = claimed(self.board, self.add("任务", task_id="hand"), SCOUT).task
        assigned = self.board.reassign(
            task_id="hand", owner=WORKER, expected_revision=task.revision, by="lead"
        )
        self.assertEqual(
            (assigned.status, assigned.owner, assigned.revision), ("in_progress", WORKER, 3)
        )

    def test_reassign_rejects_finished_and_tombstoned(self) -> None:
        task = completed(self.board, claimed(self.board, self.add("任务", task_id="done")).task)
        self.assert_reason(
            "WRONG_STATUS",
            lambda: self.board.reassign(
                task_id="done", owner=WORKER, expected_revision=task.revision, by="lead"
            ),
        )
        retired = self.board.delete(task_id="done", expected_revision=task.revision)
        self.assert_reason(
            "WRONG_STATUS",
            lambda: self.board.reassign(
                task_id="done", owner=WORKER, expected_revision=retired.revision, by="lead"
            ),
        )


class CycleTest(TeamTestCase):
    def test_replay_rejects_dependency_cycle(self) -> None:
        first = TeamTask(
            id="a",
            subject="a",
            description="",
            status="pending",
            owner=None,
            deps=("b",),
            write_scopes=(),
            revision=1,
        )
        second = TeamTask(
            id="b",
            subject="b",
            description="",
            status="pending",
            owner=None,
            deps=("a",),
            write_scopes=(),
            revision=1,
        )
        events = [task_event(first, "add"), task_event(second, "add")]
        with self.assertRaises(TeamBoardError) as caught:
            TeamBoard.recover(events)
        self.assertEqual(caught.exception.reason, "DEP_CYCLE")

    def test_replay_rejects_missing_dependency(self) -> None:
        orphan = TeamTask(
            id="a",
            subject="a",
            description="",
            status="pending",
            owner=None,
            deps=("ghost",),
            write_scopes=(),
            revision=1,
        )
        with self.assertRaises(TeamBoardError) as caught:
            TeamBoard.recover([task_event(orphan, "add")])
        self.assertEqual(caught.exception.reason, "BAD_PAYLOAD")

    def test_replay_accepts_acyclic_chain(self) -> None:
        first = self.add("一", task_id="one")
        second = self.add("二", task_id="two", deps=("one",))
        recovered = TeamBoard.recover(self.session.events(), enabled=True)
        self.assertEqual(recovered.list(), [first, second])
        self.assertTrue(recovered.enabled)


class TombstoneTest(TeamTestCase):
    def test_delete_keeps_a_tombstone(self) -> None:
        task = self.add("要删", task_id="gone")
        retired = self.board.delete(task_id="gone", expected_revision=task.revision)

        self.assertEqual((retired.status, retired.owner, retired.revision), ("retired", None, 2))
        self.assertIs(self.board.get("gone"), retired)
        self.assertEqual(self.board.list(), [])
        self.assertEqual(self.board.list(include_retired=True), [retired])
        self.assertEqual(self.board.active_count, 0)

    def test_delete_is_idempotent_at_current_revision(self) -> None:
        task = self.add("要删", task_id="gone")
        retired = self.board.delete(task_id="gone", expected_revision=task.revision)
        again = self.board.delete(task_id="gone", expected_revision=retired.revision)

        self.assertEqual(again, retired)
        self.assertEqual(len(self.team_events()), 2)

    def test_tombstone_blocks_id_reuse_and_lease(self) -> None:
        task = self.add("要删", task_id="gone")
        retired = self.board.delete(task_id="gone", expected_revision=task.revision)

        self.assert_reason("DUPLICATE_ID", lambda: self.add("重来", task_id="gone"))
        self.assert_reason(
            "WRONG_STATUS",
            lambda: self.board.claim(
                task_id="gone", owner=SCOUT, expected_revision=retired.revision
            ),
        )
        self.assert_reason(
            "WRONG_STATUS",
            lambda: self.board.reopen(task_id="gone", expected_revision=retired.revision),
        )

    def test_retired_dependency_stays_unfinished(self) -> None:
        setup = self.add("前置", task_id="setup")
        build = self.add("构建", task_id="build", deps=("setup",))
        self.board.delete(task_id="setup", expected_revision=setup.revision)

        error = self.assert_reason(
            "DEP_NOT_COMPLETED",
            lambda: self.board.claim(
                task_id="build", owner=SCOUT, expected_revision=build.revision
            ),
        )
        self.assertIn("setup", str(error))


class MaxTasksTest(TeamTestCase):
    def test_board_rejects_tasks_beyond_max(self) -> None:
        board = TeamBoard(enabled=True, max_tasks=2)
        first = add_task(board, "一")
        add_task(board, "二")
        self.assertEqual(board.active_count, 2)
        self.assert_reason("BOARD_FULL", lambda: add_task(board, "三"))

        board.delete(task_id=first.id, expected_revision=first.revision)
        self.assertEqual(board.active_count, 1)
        add_task(board, "三")
        self.assertEqual(board.active_count, 2)

    def test_tombstones_do_not_count_against_max(self) -> None:
        board = TeamBoard(enabled=True, max_tasks=1)
        first = add_task(board, "一")
        board.delete(task_id=first.id, expected_revision=first.revision)
        add_task(board, "二")
        self.assertEqual(board.active_count, 1)
        self.assertEqual(len(board.list(include_retired=True)), 2)


class PersistenceTest(TeamTestCase):
    def test_team_task_is_a_registered_event_type(self) -> None:
        self.assertIn("team/task", EVENT_TYPES)

    def test_each_change_writes_a_log_only_event(self) -> None:
        task = self.add("任务", task_id="logged")
        claimed_task = claimed(self.board, task).task
        completed(self.board, claimed_task)

        events = self.team_events()
        self.assertEqual(len(events), 3)
        self.assertEqual([event.seq for event in events], [1, 2, 3])
        self.assertEqual(
            [event.payload.get("op") for event in events],
            ["add", "claim", "complete"],
        )
        self.assertEqual(
            [event.payload.get("revision") for event in events],
            [1, 2, 3],
        )
        self.assertIsNone(events[0].parent_id)
        self.assertEqual(self.session.entries(), [])
        self.assertIsNone(self.session.leaf)
        self.assertEqual(self.session.messages(), [])
        self.assertIsNotNone(self.session.header)

    def test_cold_reload_replays_the_same_tasks(self) -> None:
        first = self.add("一", task_id="one", write_scopes=("src/a",))
        second = self.add("二", task_id="two", deps=("one",))
        claimed_first = claimed(self.board, first, WORKER).task
        completed(self.board, claimed_first, WORKER)
        claimed(self.board, second, SCOUT)
        expected = self.board.list()

        reopened = SessionStore(self.path, cwd=self.tmp)
        reloaded = TeamBoard(session=reopened, enabled=True)

        self.assertEqual(reloaded.list(), expected)
        restarted = reloaded.get("two")
        assert restarted is not None
        self.assertEqual(restarted.owner, SCOUT)
        self.assertEqual(completed(reloaded, restarted, SCOUT).status, "completed")

    def test_recover_from_events_matches_live_board(self) -> None:
        self.add("一", task_id="one")
        task = self.add("二", task_id="two", deps=("one",))
        self.board.delete(task_id=task.id, expected_revision=task.revision)

        self.assertEqual(
            TeamBoard.recover(self.session.events(), enabled=True).list(include_retired=True),
            self.board.list(include_retired=True),
        )

    def test_replay_skips_other_events_and_keeps_latest_snapshot(self) -> None:
        self.assertEqual(tasks_from_events([]), [])
        other = Event(type="label", seq=1, at="", payload={}, id="label-1", parent_id=None)
        self.assertEqual(tasks_from_events([other]), [])

        task = self.add("任务", task_id="latest")
        newer = replace(task, status="in_progress", owner=SCOUT, revision=2)
        self.session.append_event(task_event(newer, "claim"))
        self.assertEqual(tasks_from_events(self.session.events()), [newer])

    def test_bad_payloads_are_rejected(self) -> None:
        good = self.add("任务", task_id="good").to_payload()
        bad_payloads: list[dict[str, JsonValue]] = [
            {**good, "id": 3},
            {**good, "subject": None},
            {**good, "status": "unknown"},
            {**good, "owner": 3},
            {**good, "deps": "one"},
            {**good, "deps": [1]},
            {**good, "revision": True},
            {**good, "attempts": -1},
            {**good, "attempts": True},
            {**good, "failure": "429"},
            {**good, "failure": {"kind": "unknown"}},
            {**good, "failure": {"kind": "rate_limit", "retry_at": True}},
            {k: v for k, v in good.items() if k != "description"},
        ]
        for payload in bad_payloads:
            with self.subTest(payload=payload), self.assertRaises(TeamBoardError) as caught:
                tasks_from_events(
                    [
                        Event(
                            type="team/task",
                            seq=1,
                            at="",
                            payload=payload,
                            id="bad",
                            parent_id=None,
                        )
                    ]
                )
            self.assertEqual(caught.exception.reason, "BAD_PAYLOAD")

    def test_rejected_mutations_write_no_events(self) -> None:
        self.add("任务", task_id="quiet")
        before = len(self.team_events())
        with self.assertRaises(TeamBoardError):
            self.board.claim(task_id="quiet", owner=SCOUT, expected_revision=99)
        with self.assertRaises(TeamBoardError):
            self.board.complete(task_id="quiet", owner=SCOUT, expected_revision=1)
        self.assertEqual(len(self.team_events()), before)


class DisabledTest(unittest.TestCase):
    def test_default_board_rejects_all_writes(self) -> None:
        board = TeamBoard()
        self.assertFalse(board.enabled)
        self.assertEqual(board.list(), [])
        operations: list[Callable[[], object]] = [
            lambda: board.add(subject="任务"),
            lambda: board.claim(task_id="x", owner=SCOUT, expected_revision=1),
            lambda: board.complete(task_id="x", owner=SCOUT, expected_revision=1),
            lambda: board.release(task_id="x", owner=SCOUT, expected_revision=1),
            lambda: board.reopen(task_id="x", expected_revision=1),
            lambda: board.reassign(task_id="x", owner=SCOUT, expected_revision=1, by="lead"),
            lambda: board.delete(task_id="x", expected_revision=1),
        ]
        for operation in operations:
            with self.assertRaises(TeamBoardError) as caught:
                operation()
            self.assertEqual(caught.exception.reason, "DISABLED")

    def test_disabled_board_still_reads_the_log(self) -> None:
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "lead.jsonl"
            session = SessionStore(path, cwd=tmp)
            enabled = TeamBoard(session=session, enabled=True)
            task = enabled.add(subject="任务", task_id="kept")

            disabled = TeamBoard(session=SessionStore(path, cwd=tmp))
            self.assertFalse(disabled.enabled)
            self.assertEqual(disabled.get("kept"), task)
            self.assertEqual(disabled.list(), [task])
            with self.assertRaises(TeamBoardError) as caught:
                disabled.add(subject="任务")
            self.assertEqual(caught.exception.reason, "DISABLED")


class ScopeWarningTest(TeamTestCase):
    def test_claim_warns_on_overlapping_write_scopes(self) -> None:
        first = self.add("一", task_id="a", write_scopes=("src/agent",))
        second = self.add("二", task_id="b", write_scopes=("src/agent/team.py",))
        claimed(self.board, first, SCOUT)

        claim = claimed(self.board, second, WORKER)
        self.assertEqual(claim.overlaps, ("a",))
        self.assertEqual(claim.task.status, "in_progress")

    def test_non_overlapping_and_finished_tasks_do_not_warn(self) -> None:
        first = self.add("一", task_id="a", write_scopes=("src/",))
        second = self.add("二", task_id="b", write_scopes=("docs/",))
        third = self.add("三", task_id="c", write_scopes=("src/agent/team.py",))
        fourth = self.add("四", task_id="d", write_scopes=("src/other.py",))

        claim = claimed(self.board, first, SCOUT)
        self.assertEqual(claim.overlaps, ())
        self.assertEqual(claimed(self.board, second, WORKER).overlaps, ())
        self.assertEqual(claimed(self.board, third, WORKER).overlaps, ("a",))

        finished = completed(self.board, claim.task, SCOUT)
        self.assertEqual(finished.status, "completed")
        self.assertEqual(claimed(self.board, fourth, SCOUT).overlaps, ())

    def test_scope_paths_are_normalized_before_comparing(self) -> None:
        first = self.add("一", task_id="a", write_scopes=("src\\agent\\",))
        second = self.add("二", task_id="b", write_scopes=("src/agent/team.py",))
        claimed(self.board, first, SCOUT)
        self.assertEqual(claimed(self.board, second, WORKER).overlaps, ("a",))


class TeamToolTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = TemporaryDirectory()
        self.board = TeamBoard(enabled=True)
        self.tools = all_tools(self.board)
        self.add_tool = self.tools[0]
        self.claim_tool = self.tools[1]
        self.complete_tool = self.tools[2]
        self.release_tool = self.tools[3]
        self.reopen_tool = self.tools[4]
        self.reassign_tool = self.tools[5]
        self.list_tool = self.tools[6]

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_tools_declare_distinct_names_and_registry_accepts_them(self) -> None:
        names = [tool.name for tool in self.tools]
        self.assertEqual(
            names,
            [
                "team_task_add",
                "team_task_claim",
                "team_task_complete",
                "team_task_release",
                "team_task_reopen",
                "team_task_reassign",
                "team_task_list",
            ],
        )
        registry = ToolRegistry()
        for tool in self.tools:
            registry.add(tool)
        self.assertEqual(len(registry.declarations()), 7)
        self.assertFalse(self.add_tool.read_only)
        self.assertTrue(self.list_tool.read_only)

        for tool in self.tools:
            with self.subTest(tool=tool.name), self.assertRaises(ValueError):
                tool.prepare_arguments([1])
            self.assertEqual(tool.prepare_arguments({"task_id": "x"}), {"task_id": "x"})

    def test_tools_drive_the_whole_task_lifecycle(self) -> None:
        task_id, revision = add_via_tool(self.add_tool, "工具建任务")
        self.assertEqual(revision, 1)

        result = call_tool(
            self.claim_tool,
            {"task_id": task_id, "owner": SCOUT, "expected_revision": revision},
        )
        self.assertFalse(result.is_error)
        self.assertEqual(structured_text(result, "status"), "in_progress")
        self.assertEqual(structured_text(result, "owner"), SCOUT)

        result = call_tool(
            self.complete_tool,
            {"task_id": task_id, "owner": SCOUT, "expected_revision": 2},
        )
        self.assertFalse(result.is_error)
        self.assertEqual(structured_text(result, "status"), "completed")

        result = call_tool(self.reopen_tool, {"task_id": task_id, "expected_revision": 3})
        self.assertFalse(result.is_error)
        self.assertEqual(structured_text(result, "status"), "pending")

        result = call_tool(self.list_tool, {"status": "pending"})
        self.assertIn(task_id, result_text(result))

        result = call_tool(
            self.reassign_tool,
            {"task_id": task_id, "owner": WORKER, "by": "lead", "expected_revision": 4},
        )
        self.assertFalse(result.is_error)
        self.assertEqual(structured_text(result, "owner"), WORKER)

        result = call_tool(
            self.release_tool,
            {"task_id": task_id, "owner": WORKER, "expected_revision": 5},
        )
        self.assertFalse(result.is_error)
        self.assertEqual(structured_text(result, "status"), "pending")

        result = call_tool(self.list_tool, {"status": "retired"})
        self.assertEqual(result_text(result), "(没有任务)")

        task = self.board.get(task_id)
        assert task is not None
        result = call_tool(self.list_tool, {})
        self.assertIn("subject=工具建任务", result_text(result))

    def test_add_tool_accepts_dependencies_and_write_scopes(self) -> None:
        first_id, _ = add_via_tool(self.add_tool, "前置")
        result = call_tool(
            self.add_tool,
            {
                "subject": "后置",
                "description": "等前置完成",
                "deps": [first_id],
                "write_scopes": ["src/a", "src/a"],
            },
        )
        self.assertFalse(result.is_error)
        task = self.board.get(structured_text(result, "id"))
        assert task is not None
        self.assertEqual(task.deps, (first_id,))
        self.assertEqual(task.write_scopes, ("src/a",))
        self.assertEqual(task.description, "等前置完成")

    def test_list_filters_and_tombstones(self) -> None:
        first = add_task(self.board, "一")
        call_tool(
            self.claim_tool,
            {"task_id": first.id, "owner": SCOUT, "expected_revision": first.revision},
        )
        second = add_task(self.board, "二")
        self.board.delete(task_id=second.id, expected_revision=second.revision)

        result = call_tool(self.list_tool, {"status": "in_progress"})
        self.assertEqual(
            result_text(result),
            f"- {first.id} status=in_progress owner=lead/scout revision=2 subject=一 attempts=1",
        )
        result = call_tool(self.list_tool, {"owner": WORKER})
        self.assertIn("(没有任务)", result_text(result))
        result = call_tool(self.list_tool, {"include_retired": True})
        self.assertEqual(structured_int(result, "count"), 2)

    def test_claim_warning_text_and_overlaps_payload(self) -> None:
        first = add_task(self.board, "一", write_scopes=("src",))
        second = add_task(self.board, "二", write_scopes=("src/team.py",))
        call_tool(
            self.claim_tool,
            {"task_id": first.id, "owner": SCOUT, "expected_revision": first.revision},
        )
        result = call_tool(
            self.claim_tool,
            {"task_id": second.id, "owner": WORKER, "expected_revision": second.revision},
        )
        self.assertIn(f"warning: write_scopes 与 {first.id} 重叠", result_text(result))
        self.assertEqual(structured(result)["overlaps"], [first.id])

    def test_board_rejections_become_error_results(self) -> None:
        task = add_task(self.board, "任务")
        result = call_tool(
            self.complete_tool,
            {"task_id": task.id, "owner": SCOUT, "expected_revision": task.revision},
        )
        self.assertTrue(result.is_error)
        self.assertIn("WRONG_STATUS", result_text(result))

        result = call_tool(
            self.claim_tool,
            {"task_id": task.id, "owner": SCOUT, "expected_revision": 99},
        )
        self.assertTrue(result.is_error)
        self.assertIn("STALE_REVISION", result_text(result))

    def test_disabled_board_turns_tool_calls_into_errors(self) -> None:
        tool = TeamTaskAddTool(TeamBoard())
        result = call_tool(tool, {"subject": "任务"})
        self.assertTrue(result.is_error)
        self.assertIn("DISABLED", result_text(result))

    def test_bad_parameters_become_error_results(self) -> None:
        cases: list[tuple[Tool, dict[str, JsonValue]]] = [
            (self.add_tool, {}),
            (self.add_tool, {"subject": "任务", "description": 7}),
            (self.add_tool, {"subject": "任务", "deps": 5}),
            (self.add_tool, {"subject": "任务", "write_scopes": [""]}),
            (self.claim_tool, {"task_id": "x", "owner": SCOUT, "expected_revision": "2"}),
            (self.claim_tool, {"task_id": "x", "owner": SCOUT, "expected_revision": 0}),
            (self.release_tool, {"task_id": "x", "owner": SCOUT, "expected_revision": "2"}),
            (self.reopen_tool, {"task_id": "x", "expected_revision": 0}),
            (self.list_tool, {"status": "unknown"}),
            (self.list_tool, {"include_retired": "yes"}),
            (self.reassign_tool, {"task_id": "x", "owner": SCOUT, "expected_revision": 1}),
        ]
        for tool, params in cases:
            with self.subTest(tool=tool.name, params=params):
                result = call_tool(tool, params)
                self.assertTrue(result.is_error)
                self.assertTrue(result_text(result))


if __name__ == "__main__":
    unittest.main()
