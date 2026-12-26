"""One real core and router, offline providers only. Synchronize on events, never sleeps."""

import asyncio

import pytest

from exo.core.engine import CoreEngine
from exo.core.models.decision import DecisionError, ask_choice_result
from exo.core.models.fake import FakeProvider, tool_turn
from exo.core.seats import Seat
from exo.core.types import ProviderEvent
from exo.model_spend import SpendJournal
from exo.protocol import schema as s
from exo.server.app import Dispatcher


def engine(path, **kw):
    eng = CoreEngine(path, {"roles": {"main": ["fake:default"], "aux": ["fake:aux"],
                                      "fast": ["fake:fast"], "deep": ["fake:deep"]}},
                     env={}, cwd=str(path), **kw)
    eng.router.instances["fake"] = FakeProvider(["ok"], repeat=True)
    return eng


async def command(eng, body, *, caller="principal:tui", error=None):
    reply = await Dispatcher(eng, caller=caller).run(s.Command.of(body))
    if error:
        assert not reply.ok and reply.error.code == error, reply
    else:
        assert reply.ok, reply.error
        return reply.result


def events(eng, sid, kind):
    return [event.body for event in eng.store.events_since(session=sid) if isinstance(event.body, kind)]


def test_interleaved_turns_keep_their_model_across_steer_and_reselection(tmp_path):
    async def run():
        eng = engine(tmp_path)
        fake = eng.router.instances["fake"]
        entered, release = asyncio.Event(), asyncio.Event()
        stream = fake.stream

        async def hold_first(*args, **opts):
            if not entered.is_set():
                entered.set()
                await release.wait()
            async for event in stream(*args, **opts):
                yield event

        fake.stream = hold_first
        a = (await command(eng, s.SessionCreate()))["session"]["id"]
        b = (await command(eng, s.SessionCreate()))["session"]["id"]
        selected = await command(eng, s.ModelsSet(session=a, model="fake:alpha"))
        assert selected["routes"] == ["fake:alpha", "fake:default"]
        first = asyncio.create_task(eng.loop.send(a, "first"))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            await command(eng, s.ModelsSet(session=b, model="fake:beta"))
            assert (await asyncio.wait_for(eng.loop.send(b, "second"), 5)).stop_reason == "end"
            await command(eng, s.ModelsSet(session=a, model="fake:next"))
            assert await eng.loop.send(a, "keep going", mode="steer") is None
        finally:
            release.set()
            result = await asyncio.wait_for(first, 5)
        assert result.stop_reason == "end"
        assert eng.store.get_session(a).model == "fake:next"
        assert (await eng.loop.send(a, "next")).stop_reason == "end"
        assert [c["opts"]["model"] for c in fake.calls] == ["beta", "alpha", "alpha", "next"]
        # The D-028 cache key is deliberately shared. It must never be the routing key.
        assert len({c["opts"]["session_id"] for c in fake.calls}) == 1
        assert [e.model for e in events(eng, a, s.TurnStarted)] == ["fake:alpha", "fake:next"]
        for sid, expected in [(a, ["fake:alpha", "fake:alpha", "fake:next"]), (b, ["fake:beta"])]:
            calls = events(eng, sid, s.ModelCall)
            assert [c.requested for c in calls] == [c.route for c in calls] == expected
            assert [e.model for e in events(eng, sid, s.UsageUpdated)] == expected
        assert eng.loop.model == "fake:default" and eng.router.roles["main"] == ["fake:default"]
        assert "running on: fake:next" in eng.trace_text(a)
        assert "chain: fake:next, fake:default" in eng.trace_text(a)
        await eng.close()

    asyncio.run(run())


def test_principal_selection_survives_fork_and_restart_but_legacy_metadata_is_inert(tmp_path):
    async def run():
        eng = engine(tmp_path)
        a = (await command(eng, s.SessionCreate(model="fake:chosen")))["session"]["id"]
        child = (await command(eng, s.SessionFork(session=a)))["session"]["id"]
        await command(eng, s.ModelsSet(session=a, model="fake:other"))
        await command(eng, s.ModelsSet(session=a, role="aux", model="fake:summary"))
        assert eng.store.get_session(a).model == "fake:other"
        legacy = eng.store.create_session(agent=eng.agent, model="fake:untrusted").id
        await eng.close()

        eng = engine(tmp_path)
        await command(eng, s.ModelsSet(model="fake:new-default"))
        for sid in [a, child, legacy]:
            await command(eng, s.SessionResume(session=sid))
            assert (await eng.loop.send(sid, "hello")).stop_reason == "end"
        assert [c["opts"]["model"] for c in eng.router.instances["fake"].calls] == [
            "other", "chosen", "new-default"]
        await eng.close()

    asyncio.run(run())


def test_no_model_authority_from_creation_or_invalid_target(tmp_path):
    async def run():
        eng = engine(tmp_path, seat=Seat(name="mine"))
        sid = (await command(eng, s.SessionCreate(), caller="local"))["session"]["id"]
        foreign = eng.store.create_session(agent="other", seat="mine").id
        await command(eng, s.SessionCreate(model="fake:bad"), caller="local", error="forbidden")
        await command(eng, s.ModelsSet(session=sid, model="fake:bad"), caller="local", error="forbidden")
        for target in ("", "missing", foreign):
            await command(eng, s.ModelsSet(session=target, model="fake:bad"), error="not_found")
        for ref in ("not-a-route", "unknown:x", "muse-cli:aux-only"):
            await command(eng, s.ModelsSet(session=sid, model=ref), error="bad_model")
            await command(eng, s.SessionCreate(model=ref), error="bad_model")
        assert eng.router.roles["main"] == ["fake:default"]
        assert eng.store.get_session(sid).model == "fake:default"
        assert len(eng.store.list_sessions()) == 2
        await eng.close()

    asyncio.run(run())


def test_session_fallback_keeps_requested_route_and_subscription_boundary(tmp_path):
    async def run():
        eng = engine(tmp_path)
        absent = ProviderEvent(kind="error", status=404, error="missing model", retryable=True)
        fake = eng.router.instances["fake"] = FakeProvider([absent, "fallback", "must not run"])
        sid = (await command(eng, s.SessionCreate(model="fake:missing")))["session"]["id"]
        assert (await eng.loop.send(sid, "fallback")).stop_reason == "end"
        call, = events(eng, sid, s.ModelCall)
        assert (call.requested, call.route) == ("fake:missing", "fake:default")
        assert eng.store.get_session(sid).model == "fake:missing"
        await command(eng, s.ModelsSet(session=sid, model="chatgpt:plan"))
        assert (await eng.loop.send(sid, "no login")).stop_reason == "error"
        assert [c["opts"]["model"] for c in fake.calls] == ["missing", "default"]
        assert eng.router.roles["main"] == ["fake:default"]
        await eng.close()

    asyncio.run(run())


def test_spend_policy_refuses_unpriced_session_route_before_dispatch(tmp_path):
    async def run():
        path = tmp_path / "journal.sqlite"
        journal_id = SpendJournal.provision(path, "alice")
        spend = dict(journal=str(path), journal_id=journal_id, principal="alice", daily_usd="1",
                     monthly_usd="2", routes={})
        eng = CoreEngine(tmp_path, {"roles": {"main": ["fake:free"]}, "spend": spend}, env={})
        eng.router.instances["other"] = paid = FakeProvider(["never called"])
        sid = (await command(eng, s.SessionCreate(model="other:unpriced")))["session"]["id"]
        assert (await eng.loop.send(sid, "stop")).stop_reason == "error"
        assert events(eng, sid, s.ModelCall)[0].attempts == [
            {"route": "other:unpriced", "outcome": "spend_refused"}]
        assert paid.calls == []
        normal = (await command(eng, s.SessionCreate()))["session"]["id"]
        assert (await eng.loop.send(normal, "offline")).stop_reason == "end"
        assert events(eng, normal, s.ModelCall)[0].route == "fake:free"
        await eng.close()

    asyncio.run(run())


def test_session_selection_cannot_raise_delegation_cap_or_be_its_own_gate(tmp_path):
    async def run():
        eng = engine(tmp_path)
        eng.router.set_role("decision", [])
        eng.router.set_role("aux", ["fake:fast"])
        sid = (await command(eng, s.SessionCreate(model="fake:fast")))["session"]["id"]
        assert eng.agents._cap(sid, "deep") == "fast"
        fake = eng.router.instances["fake"] = FakeProvider([tool_turn("glob", {"pattern": "*"}), "ok"])
        checked = []

        async def check_gate():
            await command(eng, s.ModelsSet(session=sid, model="fake:deep"))
            with pytest.raises(DecisionError, match="no decision route"):
                await ask_choice_result(eng.router, "state", "question", ["a", "b"], spare="main")
            checked.append(eng.agents._cap(sid, "deep"))
            return {"action": "block", "message": "denied"}

        eng.plugins.hooks.register("pre_tool_call", check_gate, "test-gate")
        assert (await eng.loop.send(sid, "hello")).stop_reason == "end"
        assert checked == ["fast"]
        assert [c["opts"]["model"] for c in fake.calls] == ["fast", "fast"]
        assert events(eng, sid, s.ToolCompleted)[0].is_error
        await command(eng, s.ModelsSet(model="fake:fast"))
        assert eng.agents._cap(sid, "deep") == "fast"
        await eng.close()

    asyncio.run(run())


def test_changed_provider_restriction_refuses_stored_choice_without_fallback(tmp_path):
    async def run():
        eng = engine(tmp_path)
        eng.router.instances["other"] = other = FakeProvider(["must not run"])
        sid = (await command(eng, s.SessionCreate(model="other:was-valid")))["session"]["id"]
        eng.router.providers["other"] = {"roles": ["decision"]}
        result = await eng.loop.send(sid, "hello")
        assert result.stop_reason == "error" and "cannot serve role" in result.error
        assert not other.calls and not eng.router.instances["fake"].calls
        await eng.close()

    asyncio.run(run())


def test_missing_configured_provider_still_falls_back_for_an_unselected_session(tmp_path):
    async def run():
        eng = CoreEngine(tmp_path, {"roles": {"main": ["removed:missing", "fake:offline"]}}, env={})
        sid = (await command(eng, s.SessionCreate()))["session"]["id"]
        assert (await eng.loop.send(sid, "hello")).stop_reason == "end"
        assert events(eng, sid, s.ModelCall)[0].route == "fake:offline"
        await eng.close()

    asyncio.run(run())


def test_active_worker_does_not_suppress_the_gate_decision(tmp_path):
    async def run():
        eng = engine(tmp_path)
        eng.router.set_role("decision", [])
        eng.router.set_role("aux", ["fake:fast"])
        sid = (await command(eng, s.SessionCreate()))["session"]["id"]
        eng.router.instances["fake"] = FakeProvider([tool_turn("glob", {"pattern": "*"}), '{"choice":"deny"}', "ok"])
        verdicts = []

        async def check_gate():
            verdict = await ask_choice_result(eng.router, "state", "question", ["allow", "deny"], spare="main")
            verdicts.append((verdict.route, verdict.choice))
            return {"action": "block", "message": "denied"}

        eng.plugins.hooks.register("pre_tool_call", check_gate, "test-gate")
        brief = eng.agents._brief(sid, 0, {"goal": "review", "tier": "fast"}, str(tmp_path))
        await eng.agents.run(sid, brief)
        assert verdicts == [("fake:fast", "deny")]
        await eng.close()

    asyncio.run(run())


def test_worker_main_fallback_obeys_parent_selection_and_subscription_boundary(tmp_path):
    async def run():
        eng = engine(tmp_path)
        eng.router.set_role("standard", [])
        sid = (await command(eng, s.SessionCreate()))["session"]["id"]
        fake = eng.router.instances["fake"]
        for model, status in [("fake:chosen", "done"), ("chatgpt:plan", "failed")]:
            await command(eng, s.ModelsSet(session=sid, model=model))
            brief = eng.agents._brief(sid, 0, {"goal": "review", "tier": "standard"}, str(tmp_path))
            receipt = await eng.agents._attempts(sid, brief)
            assert (receipt.model, receipt.status) == (model, status)
        assert [c["opts"]["model"] for c in fake.calls] == ["chosen"]
        await eng.close()

    asyncio.run(run())


def test_worker_failure_cannot_skip_subscription_to_reach_a_paid_default(tmp_path):
    async def run():
        eng = engine(tmp_path, max_retries=0)
        eng.router.set_role("standard", ["fake:worker"])
        missing = ProviderEvent(kind="error", status=404, error="missing model", retryable=True)
        eng.router.instances["fake"] = fake = FakeProvider([missing, "must not run"])
        eng.router.providers["chatgpt"]["roles"] = ["main"]
        sid = (await command(eng, s.SessionCreate(model="chatgpt:plan")))["session"]["id"]
        brief = eng.agents._brief(sid, 0, {"goal": "review", "tier": "standard"}, str(tmp_path))
        receipt = await eng.agents._attempts(sid, brief)
        assert receipt.status == "failed"
        assert [c["opts"]["model"] for c in fake.calls] == ["worker"]
        await eng.close()

    asyncio.run(run())


@pytest.mark.parametrize("first_available", [False, True])
def test_worker_subscription_boundary_also_holds_without_session_selection(tmp_path, first_available):
    async def run():
        eng = engine(tmp_path, max_retries=0)
        eng.router.set_role("main", ["fake:default", "fake:backup"])
        first = ["fake:default"] if first_available else []
        eng.router.set_role("standard", [*first, "chatgpt:plan", "fake:secondary"])
        missing = ProviderEvent(kind="error", status=404, error="missing model", retryable=True)
        eng.router.instances["fake"] = fake = FakeProvider([missing, "must not run"])
        sid = (await command(eng, s.SessionCreate()))["session"]["id"]
        brief = eng.agents._brief(sid, 0, {"goal": "review", "tier": "standard"}, str(tmp_path))
        receipt = await eng.agents._attempts(sid, brief)
        assert receipt.status == "failed"
        assert [c["opts"]["model"] for c in fake.calls] == (["default"] if first_available else [])
        await eng.close()

    asyncio.run(run())
