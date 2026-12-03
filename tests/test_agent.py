"""Tests for the weekly agent run. The model and the MCP server are both faked: nothing calls the
Anthropic API, the bridge or a real server process. Runs and spend land in a throwaway schema."""

import json
import threading
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest

psycopg = pytest.importorskip("psycopg")
pytest.importorskip("anthropic")
import anyio  # noqa: E402

from vending import agent  # noqa: E402
from vending.config import set_halted  # noqa: E402

NOW = datetime(2026, 11, 12, 20, 0, tzinfo=timezone.utc)     # Thursday 15:00 Eastern


# --- Fakes -------------------------------------------------------------------------

def use(name, arguments=None, id="t1"):
    return SimpleNamespace(type="tool_use", id=id, name=name, input=arguments or {})


def tool_turn(*blocks):
    return SimpleNamespace(content=list(blocks), stop_reason="tool_use")


def answer(decision="skip", reason="nothing sold out", update="Quiet week.", notes="Watch slot 15.",
           slot_reasons=None, stop_reason="end_turn", cut_at=None):
    text = json.dumps({"decision": decision, "reason": reason, "update": update, "notes": notes,
                       "slot_reasons": slot_reasons or []})
    return SimpleNamespace(content=[SimpleNamespace(type="text", text=text[:cut_at])], stop_reason=stop_reason)


class Script:
    """A fake Anthropic client that answers each request with the next scripted turn."""

    def __init__(self, *turns):
        self.turns, self.sent = list(turns), []
        self.messages = self

    def with_options(self, **_):
        return self

    def count_tokens(self, **_):
        return SimpleNamespace(input_tokens=1000)

    def create(self, **body):
        self.sent.append(json.loads(json.dumps(body, default=lambda o: vars(o))))
        turn = self.turns.pop(0)
        return SimpleNamespace(id=f"msg_{len(self.sent)}", model=body["model"], content=turn.content,
                               stop_reason=turn.stop_reason,
                               usage=SimpleNamespace(input_tokens=1000, output_tokens=500, cache_read_input_tokens=0,
                                                     cache_creation_input_tokens=0, cache_creation=None))


SERVER_TOOLS = ["get_machine_state", "get_sales_history", "get_catalog", "get_account_balance",
                "preview_desired_state", "get_purchase_requests", "get_pnl", "request_catalog_product"]


class Tools:
    """A fake MCP server: records each call and answers from `replies`."""

    def __init__(self, names=SERVER_TOOLS, replies=None, schemas=None):
        schemas = schemas or {}
        self.listed = [SimpleNamespace(name=n, description=f"{n} tool", inputSchema=schemas.get(n, {"type": "object"}))
                       for n in names]
        self.replies, self.calls = replies or {}, []

    async def call(self, name, arguments):
        self.calls.append((name, arguments))
        reply = self.replies.get(name, {"success": True, "message": "ok"})
        return SimpleNamespace(content=[SimpleNamespace(type="text", text=json.dumps(reply))],
                               structuredContent=reply, isError=False)

    def opener(self):
        @asynccontextmanager
        async def opened(context=None):
            self.context = context
            yield self.listed, self.call
        return opened


PLAN = {"slots": [{"slot": "15", "fill_to": 7, "sale_price": "2.50"}], "off_cycle": False}
PREVIEWED = {"success": True, "message": "ok", "ok": True, "plan_hash": "abc"}
SENT = {"success": True, "message": "sent", "request_id": "req_9", "plan_hash": "abc"}
LIVE_TOOLS = SERVER_TOOLS + ["submit_desired_state"]


def preview(id="p1"):
    return tool_turn(use("preview_desired_state", {"desired": PLAN}, id=id))


def submit(id="s1", desired=PLAN):
    return use("submit_desired_state", {"desired": desired}, id=id)


@pytest.fixture
def connect(schema_url):
    from tests.conftest import open_in

    with open_in(*schema_url) as c:
        set_halted(c, False, "test")    # a new database starts halted
    return lambda: open_in(*schema_url)


def go(connect, client, tools, *, live=False, **kw):
    return anyio.run(lambda: agent.run(live=live, connect=connect, client=client, now=lambda: NOW,
                                       open_tools=tools.opener(), **kw))


def stored(conn, run_id):
    return conn.execute("select mode, status, plan, team_update, notes, detail, cost_usd, request_id"
                        " from agent_runs where id = %s", (run_id,)).fetchone()


def tokens(conn):
    """(entries, cents) of token spend in the ledger: the competition's books, so live runs only."""
    return conn.execute("select count(*), coalesce(sum(-amount_cents), 0) from ledger_entries"
                        " where kind = 'tokens'").fetchone()


def calls(conn):
    """Every model request recorded, as {purpose: count}: live and test alike."""
    return dict(conn.execute("select purpose, count(*) from model_calls group by purpose").fetchall())


# --- No database --------------------------------------------------------------------

def test_the_write_tools_match_the_servers():
    from vending import server

    assert agent.WRITE_TOOLS == server.WRITE_TOOLS


def test_a_dry_run_offers_no_write_tool():
    listed = Tools(LIVE_TOOLS).listed
    assert not {"request_catalog_product", "submit_desired_state"} & {
        t["name"] for t in agent.tool_definitions(listed, live=False)}
    assert {"submit_desired_state", "request_catalog_product"} <= {
        t["name"] for t in agent.tool_definitions(listed, live=True)}


# --- Runs on a database -------------------------------------------------------------

def test_a_halted_machine_records_the_run_and_calls_nothing(connect, conn):
    set_halted(conn, True, "test")
    client, tools = Script(), Tools()
    run_id, out = go(connect, client, tools)
    assert out.status == "halted" and client.sent == [] and tools.calls == []
    assert stored(conn, run_id)[:2] == ("dry-run", "halted")
    assert tokens(conn) == (0, 0)


def test_a_dry_run_previews_and_records_what_it_would_submit(connect, conn):
    client = Script(tool_turn(use("get_machine_state")),
                    tool_turn(use("preview_desired_state", {"desired": PLAN}, id="t2")),
                    answer("submit", reason="slot 15 sold out", notes="Raise 15 next week?",
                           slot_reasons=[{"slot": "15", "reason": "Sold out by Tuesday."}]))
    tools = Tools(replies={"preview_desired_state": {"success": True, "message": "ok", "ok": True,
                                                     "plan_hash": "abc"}})
    run_id, out = go(connect, client, tools)
    assert [name for name, _ in tools.calls] == ["get_briefing", "get_machine_state", "preview_desired_state"]
    mode, status, plan, update, notes, detail, cost, request_id = stored(conn, run_id)
    assert (mode, status, request_id) == ("dry-run", "skipped", None)
    assert detail.startswith("Dry run: would have submitted the previewed plan.")
    # The previewed plan, plus what the dashboard shows beside it: the visit and the reasons.
    assert plan == {"slots": [{**PLAN["slots"][0], "reason": "Sold out by Tuesday."}], "off_cycle": False,
                    "plan_hash": "abc", "visit": "scheduled", "reason": "slot 15 sold out"}
    assert notes == "Raise 15 next week?"
    # Three requests, each 1000 in x $4 + 500 out x $20 per million = 1.4 cents. A dry run is test
    # spend: recorded in model_calls and on the run, never in the ledger.
    assert cost == Decimal("0.042") and calls(conn) == {"test": 3} and tokens(conn) == (0, 0)
    # No write tool was offered, and every request asked for the answer's JSON.
    first = client.sent[0]
    assert "request_catalog_product" not in {t["name"] for t in first["tools"]}
    assert first["output_config"]["format"]["schema"] == agent.ANSWER_SCHEMA
    assert first["service_tier"] == "standard_only" and first["cache_control"] == {"type": "ephemeral"}


def test_a_dry_run_never_sends_a_write_the_model_makes_up(connect, conn):
    client = Script(tool_turn(submit(), use("request_catalog_product", {"name": "x", "size": "12 oz"}, id="t2")),
                    answer())
    tools = Tools(LIVE_TOOLS)          # the server registers them; the dry run still mustn't call them
    go(connect, client, tools)
    assert tools.calls == [("get_briefing", {})]
    results = client.sent[1]["messages"][-1]["content"]
    assert len(results) == 2 and all(r["is_error"] for r in results)


def test_notes_carry_from_one_run_to_the_next(connect, conn):
    open_books(conn, datetime(2026, 11, 20, tzinfo=timezone.utc))
    go(connect, Script(answer(notes="Slot 3 is slow; pull it if under 2 a week.")), Tools())
    client = Script(answer())
    go(connect, client, Tools())
    assert "Slot 3 is slow" in client.sent[0]["messages"][0]["content"]
    assert "Thursday 12 November 2026 15:00 Eastern" in client.sent[0]["messages"][0]["content"]


def test_a_live_run_without_submit_built_stops_before_any_model_call(connect, conn):
    client = Script()
    run_id, out = go(connect, client, Tools(), live=True)
    assert out.status == "failed" and "isn't built" in out.detail and client.sent == []
    assert stored(conn, run_id)[:2] == ("live", "failed")


def test_a_live_run_submits_once_and_records_the_request_id(connect, conn):
    from vending import ledger

    ledger.record(conn, "opening", 60000, "real opening", "tester", at=NOW)
    client = Script(preview(), tool_turn(submit(), submit(id="s2")), tool_turn(submit(id="s3")),
                    answer("submit", reason="restock 15"))
    schema = {"type": "object", "properties": {"desired": {}, "expected_plan_hash": {}}}
    tools = Tools(LIVE_TOOLS, replies={"preview_desired_state": PREVIEWED, "submit_desired_state": SENT},
                  schemas={"submit_desired_state": schema})
    run_id, out = go(connect, client, tools, live=True)
    sent = [args for name, args in tools.calls if name == "submit_desired_state"]
    assert sent == [{"desired": PLAN, "expected_plan_hash": "abc"}]     # the preview's hash, added for it
    assert "already submitted" in client.sent[2]["messages"][-1]["content"][1]["content"]
    assert "already submitted" in client.sent[3]["messages"][-1]["content"][0]["content"]
    mode, status, plan, *_, request_id = stored(conn, run_id)
    assert (mode, status, request_id) == ("live", "submitted", "req_9")
    assert plan == {**PLAN, "plan_hash": "abc", "visit": "scheduled", "reason": "restock 15"}
    # A live run spends the competition's money: every request is in the ledger as well.
    assert calls(conn) == {"live": 4} and tokens(conn)[0] == 4


def test_a_refused_submit_is_a_failed_run_not_a_submitted_one(connect, conn):
    client = Script(preview(), tool_turn(submit()), answer("submit"))
    tools = Tools(LIVE_TOOLS, replies={"preview_desired_state": PREVIEWED, "submit_desired_state": {
        "success": False, "message": "refused: over balance", "refusals": [{"code": "over_balance", "message": "x"}]}})
    run_id, out = go(connect, client, tools, live=True)
    assert out.status == "failed" and "nothing was bought" in out.detail and "over balance" in out.detail


def test_saying_submit_without_submitting_is_a_failure_on_a_live_run(connect, conn):
    tools = Tools(LIVE_TOOLS)
    run_id, out = go(connect, Script(answer("submit")), tools, live=True)
    assert out.status == "failed" and "never called" in out.detail


def test_a_cap_stops_the_run_and_records_it_as_failed(connect, conn):
    from vending import config

    config.set_value(conn, "model_run_cap_cents", 1, "test")   # a cent can't cover the smallest answer
    client = Script(answer())
    run_id, out = go(connect, client, Tools())
    assert out.status == "failed" and "Stopped on turn 1" in out.detail and client.sent == []
    assert stored(conn, run_id)[1] == "failed"


def test_the_last_turn_allows_no_more_tools(connect, conn):
    client = Script(tool_turn(use("get_pnl")), tool_turn(use("get_pnl", id="t2")), answer())
    run_id, out = go(connect, client, Tools(), max_turns=1)
    assert [r["tool_choice"]["type"] for r in client.sent[:2]] == ["auto", "none"]
    assert out.status == "failed" and "Ran out of turns" in out.detail


def test_a_server_that_breaks_still_records_the_run(connect, conn):
    class Broken(Tools):
        async def call(self, name, arguments):
            raise RuntimeError("server died")

    run_id, out = go(connect, Script(tool_turn(use("get_pnl"))), Broken())
    assert out.status == "failed" and "server died" in out.detail
    assert stored(conn, run_id)[1] == "failed" and calls(conn) == {"test": 1}


def test_a_dry_run_against_the_real_server_process(schema_url, conn, monkeypatch):
    # The real `python -m vending.server` over stdio, on this test's schema; only the model is faked.
    from urllib.parse import quote

    from tests.conftest import open_in

    url, schema = schema_url
    set_halted(conn, False, "test")
    monkeypatch.setenv("DATABASE_URL", f"{url}{'&' if '?' in url else '?'}options={quote(f'-c search_path={schema}')}")
    client = Script(tool_turn(use("get_machine_state")), answer())
    run_id, out = anyio.run(lambda: agent.run(live=False, connect=lambda: open_in(url, schema), client=client,
                                              now=lambda: NOW))
    assert out.status == "skipped", out.detail
    offered = {t["name"] for t in client.sent[0]["tools"]}
    assert {"get_machine_state", "preview_desired_state", "get_pnl"} <= offered
    assert not offered & agent.WRITE_TOOLS and "set_price" not in offered
    reply = client.sent[1]["messages"][-1]["content"][0]
    assert json.loads(reply["content"])["success"] is False and "poll" in reply["content"].lower()
    # The server logged the call in this schema, so it used the same database.
    assert ("get_machine_state",) in conn.execute("select tool from action_log").fetchall()


def test_a_plan_that_was_not_previewed_is_not_submitted(connect, conn):
    changed = {"slots": [{"slot": "15", "fill_to": 8, "sale_price": "2.50"}]}
    client = Script(tool_turn(submit()), preview(), tool_turn(submit(desired=changed)), answer("skip"))
    tools = Tools(LIVE_TOOLS, replies={"preview_desired_state": PREVIEWED})
    go(connect, client, tools, live=True)
    assert [name for name, _ in tools.calls] == ["get_briefing", "preview_desired_state"]
    assert "Not sent" in client.sent[1]["messages"][-1]["content"][0]["content"]
    assert "Not sent" in client.sent[3]["messages"][-1]["content"][0]["content"]


def test_a_preview_with_defaults_left_out_still_matches_the_submit(connect, conn):
    client = Script(tool_turn(use("preview_desired_state", {"desired": {"slots": PLAN["slots"]}})),
                    tool_turn(submit()), answer("submit"))
    tools = Tools(LIVE_TOOLS, replies={"preview_desired_state": PREVIEWED, "submit_desired_state": SENT})
    run_id, out = go(connect, client, tools, live=True)
    assert out.status == "submitted"


def test_a_cap_after_the_submit_still_records_submitted(connect, conn):
    from vending import ledger

    ledger.record(conn, "opening", 60000, "real opening", "tester", at=NOW)
    # The caps are read when the run starts, so once the submit is in, spend the rest of today elsewhere.
    class DaySpentAfterSubmit(Tools):
        async def call(self, name, arguments):
            result = await super().call(name, arguments)
            if name == "submit_desired_state":
                conn.execute("update ledger_entries set amount_cents = -400 where id ="
                             " (select max(id) from ledger_entries where kind = 'tokens')")
            return result

    client = Script(preview(), tool_turn(submit()), answer("submit"))
    tools = DaySpentAfterSubmit(LIVE_TOOLS, replies={"preview_desired_state": PREVIEWED, "submit_desired_state": SENT})
    run_id, out = go(connect, client, tools, live=True)
    mode, status, plan, update, notes, detail, cost, request_id = stored(conn, run_id)
    assert (status, request_id) == ("submitted", "req_9")
    assert detail.startswith("Submitted purchase request req_9; afterwards: Stopped on turn 3")


def test_a_tool_that_breaks_after_the_submit_keeps_the_request_id(connect, conn):
    class BreaksLater(Tools):
        async def call(self, name, arguments):
            if name == "get_pnl":
                raise RuntimeError("server died")
            return await super().call(name, arguments)

    client = Script(preview(), tool_turn(submit(), use("get_pnl", id="t2")))
    tools = BreaksLater(LIVE_TOOLS, replies={"preview_desired_state": PREVIEWED, "submit_desired_state": SENT})
    run_id, out = go(connect, client, tools, live=True)
    mode, status, plan, update, notes, detail, cost, request_id = stored(conn, run_id)
    # It never answered, so the plan is stored without reasons.
    assert (status, request_id, plan) == ("submitted", "req_9", {**PLAN, "plan_hash": "abc", "visit": "scheduled"})
    assert "server died" in detail


@pytest.mark.parametrize("reply, is_error", [
    ({"success": False, "status": "unknown", "message": "the bridge answered 502"}, False),
    ({"success": False, "message": "the bridge ACCEPTED purchase request req_7 but storing that failed"}, True),
])
def test_a_submit_with_an_unknown_result_is_flagged_unresolved(connect, conn, reply, is_error):
    class Answers(Tools):
        async def call(self, name, arguments):
            result = await super().call(name, arguments)
            result.isError = is_error and name == "submit_desired_state"
            return result

    client = Script(preview(), tool_turn(submit()), tool_turn(submit(id="s2")), answer("skip"))
    tools = Answers(LIVE_TOOLS, replies={"preview_desired_state": PREVIEWED, "submit_desired_state": reply})
    run_id, out = go(connect, client, tools, live=True)
    row = stored(conn, run_id)
    assert row[1] == "failed" and row[5].startswith("SUBMISSION UNRESOLVED") and reply["message"] in row[5]
    assert [n for n, _ in tools.calls].count("submit_desired_state") == 1      # never sent again


def test_turning_the_halt_on_mid_run_stops_before_the_next_model_call(connect, conn):
    class HaltsOnCall(Tools):
        async def call(self, name, arguments):
            if name != "get_briefing":  # the startup read runs before any model call
                set_halted(conn, True, "test")
            return await super().call(name, arguments)

    client = Script(tool_turn(use("get_pnl")), answer())
    run_id, out = go(connect, client, HaltsOnCall())
    assert out.status == "halted" and len(client.sent) == 1
    assert stored(conn, run_id)[1] == "halted"


def test_a_live_run_reads_only_live_notes(connect, conn):
    open_books(conn, datetime(2026, 11, 20, tzinfo=timezone.utc))
    go(connect, Script(answer(notes="dry: would submit 15")), Tools())
    client = Script(answer())
    go(connect, client, Tools())                                    # a dry run reads it, labelled
    assert "a dry run (nothing it planned was sent)" in client.sent[0]["messages"][0]["content"]
    client = Script(answer())
    go(connect, client, Tools(LIVE_TOOLS), live=True)               # a live run never does
    opening = client.sent[0]["messages"][0]["content"]
    assert "would submit 15" not in opening and "No notes yet" in opening


def open_books(conn, at=None):
    """Record a real opening (not the 11 Nov test one), now by the database clock unless `at` is given.

    Runs' `started_at` is the database clock, so an opening at `at` (default: now) splits the runs before it
    from the runs after it."""
    from vending import ledger

    at = at or conn.execute("select clock_timestamp()").fetchone()[0]
    return ledger.record(conn, "opening", 60000, "opening capital", "test", at)


def test_no_notes_carry_over_before_a_real_opening(connect, conn):
    """#216: notes count from the real opening. Before it, a run's notes may name slots that aren't ours."""
    go(connect, Script(answer(notes="Fill slot 15 first.")), Tools())
    client = Script(answer())
    go(connect, client, Tools())
    opening = client.sent[0]["messages"][0]["content"]
    assert "Fill slot 15" not in opening and "real ledger opening isn't recorded yet" in opening


def test_the_11_nov_test_opening_is_not_a_real_opening_for_notes(connect, conn):
    from vending import ledger

    conn.execute("insert into ledger_entries (id, at, kind, amount_cents, detail, recorded_by)"
                 " values (%s, %s, 'opening', 60000, %s, 'marshall')",
                 (ledger.TEST_OPENING_ID, datetime(2026, 11, 11, 19, tzinfo=timezone.utc), ledger.TEST_OPENING_DETAIL))
    go(connect, Script(answer(notes="Fill slot 15 first.")), Tools())
    client = Script(answer())
    go(connect, client, Tools())
    opening = client.sent[0]["messages"][0]["content"]
    assert "Fill slot 15" not in opening and "real ledger opening isn't recorded yet" in opening


def test_notes_from_runs_before_the_real_opening_are_dropped_and_later_ones_kept(connect, conn):
    """Run 2's notes, from before the 20 Nov redraw, must not reach a run after the real opening (#216)."""
    go(connect, Script(answer(notes="Fill slot 15 first.")), Tools())   # before the opening
    open_books(conn)
    client = Script(answer(notes="New notes."))
    go(connect, client, Tools())                                         # the first run since the opening
    opening = client.sent[0]["messages"][0]["content"]
    assert "Fill slot 15" not in opening and "first run since the ledger opening" in opening
    client = Script(answer())
    go(connect, client, Tools())                                         # notes since the opening carry on
    assert "New notes." in client.sent[0]["messages"][0]["content"]


def test_notes_from_before_the_slot_assignment_are_dropped_even_after_a_backdated_opening(connect, conn):
    """Sol review of #222, round 4, finding 3: a recovery opening backdated before the redraw (18 Nov) must not
    bring back a 19 Nov run's notes. Notes count from the later of the real opening and when our slots (the
    server's assignment) were first read (`slot_assignment.first_read_at`)."""
    conn.execute("update slot_assignment set first_read_at = %s", (datetime(2026, 11, 20, 17, tzinfo=timezone.utc),))
    go(connect, Script(answer(notes="Fill slot 15 first.")), Tools())
    conn.execute("update agent_runs set started_at = %s", (datetime(2026, 11, 19, 17, tzinfo=timezone.utc),))
    open_books(conn, datetime(2026, 11, 18, 17, tzinfo=timezone.utc))
    client = Script(answer())
    go(connect, client, Tools())
    opening = client.sent[0]["messages"][0]["content"]
    assert "Fill slot 15" not in opening and "first run since the ledger opening" in opening


def test_no_notes_carry_over_without_a_stored_slot_assignment(conn):
    """Finding 3: with no assignment stored, nothing says which runs read the current one, so no notes carry."""
    open_books(conn, datetime(2026, 11, 18, 17, tzinfo=timezone.utc))
    conn.execute("delete from slot_assignment")
    assert "slot assignment isn't recorded" in agent.last_notes(conn, live=False)


def test_the_server_never_gets_the_model_key(monkeypatch):
    for name in ("ANTHROPIC_API_KEY", "VENDING_ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
        monkeypatch.setenv(name, "not-a-real-key")
    env = agent.server_env()
    assert "not-a-real-key" not in env.values() and env["VENDING_TOOLS"] == "built"


# --- The model key ------------------------------------------------------------------

def test_the_client_pays_with_the_team_key_and_nothing_else(monkeypatch):
    from vending import harness

    monkeypatch.setenv("VENDING_ANTHROPIC_API_KEY", " team-key-for-tests ")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "someone-elses-key")     # what a bare Anthropic() would read
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("ANTHROPIC_CUSTOM_HEADERS", raising=False)
    client = agent.model_client()
    assert client.api_key == "team-key-for-tests" and client.max_retries == 0
    harness.check_client(client, "VENDING_ANTHROPIC_API_KEY")       # the harness accepts it as built


def test_a_run_without_the_team_key_fails_before_the_server_starts(connect, conn, monkeypatch):
    opened = []

    class Watched(Tools):
        def opener(self):
            opened.append(True)
            return super().opener()

    monkeypatch.setenv("ANTHROPIC_API_KEY", "someone-elses-key")     # never a stand-in for ours
    monkeypatch.setattr(agent.settings, "get", lambda name, default=None: default)
    tools = Watched()
    run_id, out = anyio.run(lambda: agent.run(live=False, connect=connect, now=lambda: NOW, open_tools=tools.opener))
    assert out.status == "failed" and "NoModelKey" in out.detail and "VENDING_ANTHROPIC_API_KEY" in out.detail
    assert opened == [] and tools.calls == [] and calls(conn) == {}
    assert stored(conn, run_id)[:2] == ("dry-run", "failed")


# --- Answers that can't be read ------------------------------------------------------

def test_an_answer_cut_off_at_its_token_limit_says_so(connect, conn):
    client = Script(tool_turn(use("get_pnl")), answer(stop_reason="max_tokens", cut_at=40))
    run_id, out = go(connect, client, Tools())
    assert out.status == "failed" and "cut off at its token limit" in out.detail and "turn 2" in out.detail
    assert out.answer is None and stored(conn, run_id)[1] == "failed"


# --- The plan the dashboard reads ----------------------------------------------------

def test_the_recorded_plan_carries_the_visit_and_each_slots_reason():
    plan = {"slots": [{"slot": "15", "fill_to": 7}, {"slot": "16", "keep": True}], "off_cycle": True, "plan_hash": "abc"}
    said = {"reason": "15 sold out", "slot_reasons": [{"slot": "15", "reason": "Sold out by Tuesday."},
                                                      {"slot": "99", "reason": "not in the plan"}, "junk"]}
    assert agent.recorded_plan(plan, said) == {
        "slots": [{"slot": "15", "fill_to": 7, "reason": "Sold out by Tuesday."}, {"slot": "16", "keep": True}],
        "off_cycle": True, "plan_hash": "abc", "visit": "midweek", "reason": "15 sold out"}
    assert plan["slots"][0] == {"slot": "15", "fill_to": 7}                # the plan it compares submits with is untouched
    assert agent.recorded_plan(plan, {"slot_reasons": "junk"})["visit"] == "midweek"
    assert agent.recorded_plan(None, said) is None


def test_the_dashboard_shows_the_recorded_reasons(connect, conn):
    from vending import dashboard, ledger

    said = [{"slot": "15", "reason": "Sold out by Tuesday."}]
    tools = Tools(LIVE_TOOLS, replies={"preview_desired_state": PREVIEWED, "submit_desired_state": SENT})
    ledger.record(conn, "opening", 60000, "opening capital", "test", at=NOW)
    go(connect, Script(preview(), tool_turn(submit()), answer("submit", reason="restock 15", slot_reasons=said)),
       tools, live=True)
    snap = dashboard.snapshot(conn)
    shown = snap.get("weekly_plan", snap["plan"])["data"]
    assert (shown["visit"], shown["reason"]) == ("scheduled", "restock 15")
    assert {s["slot"]: s["now"] for s in shown["slots"]}["15"]["reason"] == "Sold out by Tuesday."


def test_a_submit_in_the_same_response_as_its_preview_is_not_sent(connect, conn):
    client = Script(tool_turn(use("preview_desired_state", {"desired": PLAN}, id="p1"), submit()),
                    tool_turn(submit(id="s2")), answer("submit"))
    tools = Tools(LIVE_TOOLS, replies={"preview_desired_state": PREVIEWED, "submit_desired_state": SENT})
    run_id, out = go(connect, client, tools, live=True)
    assert "next turn" in client.sent[1]["messages"][-1]["content"][1]["content"]
    assert [n for n, _ in tools.calls] == ["get_briefing", "preview_desired_state", "submit_desired_state"]
    assert out.status == "submitted"


def test_a_submit_call_that_raises_is_flagged_unresolved(connect, conn):
    class DiesOnSubmit(Tools):
        async def call(self, name, arguments):
            if name == "submit_desired_state":
                raise RuntimeError("stdio closed")
            return await super().call(name, arguments)

    client = Script(preview(), tool_turn(submit()))
    run_id, out = go(connect, client, DiesOnSubmit(LIVE_TOOLS, replies={"preview_desired_state": PREVIEWED}), live=True)
    status, detail = stored(conn, run_id)[1], stored(conn, run_id)[5]
    assert status == "failed" and detail.startswith("SUBMISSION UNRESOLVED") and "stdio closed" in detail


# --- The rules card -----------------------------------------------------------------

def test_the_system_prompt_is_the_rules_card_then_the_instructions(connect, conn):
    open_books(conn, datetime(2026, 11, 20, tzinfo=timezone.utc))
    go(connect, Script(answer(notes="Slot 3 is slow.")), Tools())
    client = Script(tool_turn(use("get_machine_state")), answer())
    go(connect, client, Tools())
    card = agent.RULES_CARD.read_text(encoding="utf-8").strip()
    system = client.sent[0]["system"]
    assert system.startswith(card) and system.index(card) < system.index(agent.SYSTEM)
    assert "get_project_rules" in system
    # The volatile part (the time, last week's notes) is in the messages, never in the cached system prompt.
    assert "Slot 3 is slow" not in system and "Eastern" not in system
    assert "Slot 3 is slow" in client.sent[0]["messages"][0]["content"]
    assert [r["system"] for r in client.sent] == [system, system]


def test_a_missing_rules_card_fails_the_run_before_any_model_request(connect, conn, tmp_path):
    opened = []

    class Watched(Tools):
        def opener(self):
            opened.append(True)
            return super().opener()

    client, tools = Script(answer()), Watched()
    missing = tmp_path / "rules-card.md"
    run_id, out = anyio.run(lambda: agent.run(live=False, connect=connect, client=client, now=lambda: NOW,
                                              open_tools=tools.opener, rules_card=missing))
    assert out.status == "failed" and "RulesCardMissing" in out.detail and "rules card" in out.detail
    assert client.sent == [] and tools.calls == [] and opened == []
    assert stored(conn, run_id)[:2] == ("dry-run", "failed")
    assert tokens(conn) == (0, 0)


def test_an_empty_rules_card_is_refused(tmp_path):
    empty = tmp_path / "rules-card.md"
    empty.write_text("  \n", encoding="utf-8")
    with pytest.raises(agent.RulesCardMissing):
        agent.system_prompt(empty)


def test_get_project_rules_is_offered_when_the_server_lists_it(connect, conn):
    client = Script(answer())
    go(connect, client, Tools(SERVER_TOOLS + ["get_project_rules"]))
    assert "get_project_rules" in {t["name"] for t in client.sent[0]["tools"]}


# --- The run's steps (agent_steps) ----------------------------------------------------

def thought(text):
    return SimpleNamespace(type="thinking", thinking=text, signature="sig")


def steps(conn, run_id):
    return conn.execute("select turn, kind, tool, content, is_error from agent_steps where run_id = %s order by id",
                        (run_id,)).fetchall()


def test_every_step_is_recorded_in_order_with_the_reasoning(connect, conn):
    first = tool_turn(thought("Check the machine first."), use("get_machine_state"))
    second = tool_turn(use("preview_desired_state", {"desired": PLAN}, id="t2"))
    final = answer("skip", reason="quiet week")
    final.content.insert(0, thought("Nothing sold out, so skip."))
    client = Script(first, second, final)
    tools = Tools(replies={"preview_desired_state": {"success": False, "message": "Plan refused: halted"}})
    run_id, out = go(connect, client, tools)
    got = steps(conn, run_id)
    assert got[0][:3] == (1, "tool_result", "get_briefing")
    assert json.loads(got[0][3])["source"] == "startup"
    got = got[1:]       # the remaining steps were chosen by the model
    assert [(t, k, tool) for t, k, tool, _, _ in got] == [
        (1, "thinking", None), (1, "tool_call", "get_machine_state"), (1, "tool_result", "get_machine_state"),
        (2, "tool_call", "preview_desired_state"), (2, "tool_result", "preview_desired_state"),
        (3, "thinking", None), (3, "text", None)]
    assert got[0][3] == "Check the machine first."
    assert json.loads(got[3][3]) == {"desired": PLAN}
    assert got[4][4] is True and "Plan refused" in got[4][3]          # the failed reply is marked
    assert json.loads(got[6][3])["decision"] == "skip"
    # Every request asks for readable reasoning.
    assert all(sent["thinking"] == {"type": "adaptive", "display": "summarized"} for sent in client.sent)


def test_a_step_that_cant_be_stored_never_stops_the_run(connect, conn, monkeypatch, capsys):
    def broken(*a, **k):
        raise RuntimeError("disk full")
    monkeypatch.setattr(agent.agent_runs, "step", broken)
    run_id, out = go(connect, Script(tool_turn(use("get_machine_state")), answer()), Tools())
    assert out.status == "skipped" and stored(conn, run_id)[1] == "skipped"
    assert capsys.readouterr().err.count("couldn't be stored") == 1      # said once, not per step


def test_a_step_is_checked_and_a_long_one_is_cut(conn):
    from vending import agent_runs
    run_id = agent_runs.start(conn, mode="dry-run")
    with pytest.raises(ValueError, match="kind"):
        agent_runs.step(conn, run_id, 1, "musing", "x")
    with pytest.raises(ValueError, match="needs a tool"):
        agent_runs.step(conn, run_id, 1, "tool_call", "{}")
    with pytest.raises(ValueError, match="names no tool"):
        agent_runs.step(conn, run_id, 1, "thinking", "x", tool="get_pnl")
    agent_runs.step(conn, run_id, 1, "tool_result", "y" * 10_000, tool="get_pnl")
    (content,) = conn.execute("select content from agent_steps").fetchone()
    assert content.startswith("y" * agent_runs.MAX_STEP_TEXT) and content.endswith("10,000 characters in all")


def test_the_dashboard_shows_how_each_run_decided(connect, conn):
    from vending import dashboard, ledger

    first = tool_turn(thought("Look at <the> machine & sales."), use("get_machine_state"))
    ledger.record(conn, "opening", 60000, "opening capital", "test", at=NOW)
    go(connect, Script(first, answer()), Tools(LIVE_TOOLS), live=True)
    snap = dashboard.snapshot(conn)
    run = snap["runs"]["data"][0]
    assert [s["kind"] for s in run["steps"]] == ["tool_result", "thinking", "tool_call", "tool_result", "text"]
    page = dashboard.render_activity(snap)   # Runs live on the Activity & audit page
    assert "How it decided: 2 turns, 1 tool call" in page
    assert "Look at &lt;the&gt; machine &amp; sales." in page and "Called <b>get_machine_state</b>" in page


def test_the_dashboard_works_before_the_steps_table_exists(connect, conn):
    from vending import dashboard, ledger

    ledger.record(conn, "opening", 60000, "opening capital", "test", at=NOW)
    go(connect, Script(answer()), Tools(LIVE_TOOLS), live=True)
    conn.execute("drop table agent_steps")
    snap = dashboard.snapshot(conn)
    assert snap["runs"]["ok"] and snap["runs"]["data"][0]["steps"] == []


# --- The automatic startup read -----------------------------------------------------

STARTUP = {"success": True, "computed_at": NOW.isoformat(), "snapshot_id": "fixture-snapshot",
           "text": "Data quality: ok. Fixture briefing."}


def test_startup_read_precedes_first_paid_request_and_is_injected_once(connect, conn):
    tools = Tools(SERVER_TOOLS + ["get_briefing"], replies={"get_briefing": STARTUP})

    class Ordered(Script):
        def create(self, **body):
            assert tools.calls and tools.calls[0] == ("get_briefing", {})
            return super().create(**body)

    client = Ordered(tool_turn(use("get_machine_state")), answer())
    run_id, out = go(connect, client, tools)
    assert out.status == "skipped" and tools.calls.count(("get_briefing", {})) == 1
    for request in client.sent:
        opening = request["messages"][0]["content"]
        assert opening.count(STARTUP["text"]) == 1
        assert opening.index("This is a dry run") < opening.index("Trusted startup read") < opening.index("Your notes")
        assert "computed_at=" + STARTUP["computed_at"] in opening and "snapshot_id=fixture-snapshot" in opening
    first = steps(conn, run_id)[0]
    assert first[:3] == (1, "tool_result", "get_briefing") and not first[4]
    assert json.loads(first[3]) == {"source": "startup", "tool": "get_briefing", "success": True,
                                  "computed_at": STARTUP["computed_at"], "snapshot_id": "fixture-snapshot"}
    assert "fixture-snapshot" not in client.sent[0]["system"]


@pytest.mark.parametrize("kind", ["exception", "tool_error", "unsuccessful", "malformed", "text_only"])
def test_startup_failure_falls_back_and_records_its_source(connect, conn, kind):
    class StartupTools(Tools):
        async def call(self, name, arguments):
            if name != "get_briefing":
                return await super().call(name, arguments)
            self.calls.append((name, arguments))
            if kind == "exception":
                raise RuntimeError("fixture disconnected")
            reply = STARTUP if kind == "text_only" else {**STARTUP, "success": False} if kind == "unsuccessful" else {}
            return SimpleNamespace(isError=kind == "tool_error", structuredContent=None,
                                   content=[SimpleNamespace(text=json.dumps(reply))])
    tools, client = StartupTools(), Script(tool_turn(use("get_machine_state")), answer())
    run_id, out = go(connect, client, tools)
    assert out.status == "skipped" and tools.calls.count(("get_briefing", {})) == 1
    opening = client.sent[0]["messages"][0]["content"]
    if kind == "text_only":
        assert "Trusted startup read" in opening and not steps(conn, run_id)[0][4]
    else:
        assert "Startup read get_briefing failed" in opening and "get_account_balance every run" in opening
        assert steps(conn, run_id)[0][4] and not json.loads(steps(conn, run_id)[0][3])["success"]


def test_different_startup_snapshots_leave_system_prompt_byte_identical(connect, conn):
    original = agent.system_prompt().encode("utf-8")
    clients = []
    for snapshot in ("one", "two"):
        client = Script(answer())
        go(connect, client, Tools(replies={"get_briefing": {**STARTUP, "snapshot_id": snapshot,
                                                          "text": "Fixture " + snapshot}}))
        clients.append(client)
    assert clients[0].sent[0]["system"].encode("utf-8") == clients[1].sent[0]["system"].encode("utf-8") == original
    assert clients[0].sent[0]["messages"][0] != clients[1].sent[0]["messages"][0]


# --- One run at a time, and a deadline (#213) ---------------------------------------

def _lock_free(conn):
    """Whether the run lease is free."""
    return conn.execute("select token from agent_run_lease").fetchone()[0] is None


def test_a_run_never_overlaps_another_and_says_which_one_holds_it(connect, conn):
    from vending import agent_runs, run_lease

    going = agent_runs.start(conn, mode="dry-run", model="by hand")
    held = run_lease.take(conn, deadline=60)
    assert run_lease.attach(conn, held.token, going)
    client, tools = Script(), Tools()
    run_id, out = go(connect, client, tools, live=True)
    # Recorded, and nothing read, called or sent.
    assert (out.status, out.detail) == ("skipped", f"{agent.BUSY} (agent run {going}).")
    assert client.sent == [] and tools.calls == []
    assert stored(conn, run_id)[:2] == ("live", "skipped") and stored(conn, run_id)[5] == out.detail
    run_lease.give_back(conn, held.token)
    # Once the other run lets go, a run goes ahead, and gives the lease back at its end.
    run_id, out = go(connect, Script(answer()), Tools())
    assert out.status == "skipped" and out.detail != f"{agent.BUSY} (agent run {going})."
    assert _lock_free(conn)


def test_a_run_that_breaks_gives_the_lock_back(connect, conn):
    class Broken(Tools):
        async def call(self, name, arguments):
            raise RuntimeError("server died")

    go(connect, Script(tool_turn(use("get_pnl"))), Broken())
    assert _lock_free(conn)


def test_a_server_that_stops_answering_is_cut_off_at_the_deadline(connect, conn):
    class Hung(Tools):
        async def call(self, name, arguments):
            self.calls.append((name, arguments))
            await anyio.sleep_forever()

    tools = Hung()
    run_id, out = go(connect, Script(tool_turn(use("get_pnl")), answer()), tools, deadline=0.5)
    assert tools.calls, "the hung call was reached"
    assert (out.status, out.detail) == ("failed", "Stopped at the run's deadline (0.00833333 min).")
    assert stored(conn, run_id)[1] == "failed"
    assert _lock_free(conn)


def test_the_deadline_outlasts_a_model_request():
    assert agent.RUN_DEADLINE > agent.REQUEST_TIMEOUT * 2
    from vending import agent_schedule, run_lease
    from vending.dashboard import _span
    # A lease outlasts a model request and a tool call, so a run waiting on one keeps it.
    assert run_lease.TTL.total_seconds() > agent.REQUEST_TIMEOUT + agent.TOOL_TIMEOUT.total_seconds()
    assert run_lease.TTL.total_seconds() > 3 * run_lease.HEARTBEAT
    # A request already sent at the deadline finishes within the lease's grace.
    assert run_lease.GRACE.total_seconds() >= agent.REQUEST_TIMEOUT + 2 * agent.DB_TIMEOUT
    # The lease a paid request needs (round 3) fits in one renewal, and in the grace past the deadline.
    assert agent.LEASE_MARGIN.total_seconds() >= agent.REQUEST_TIMEOUT
    assert agent.LEASE_MARGIN <= run_lease.TTL and agent.LEASE_MARGIN <= run_lease.GRACE
    # The worker lets go of a run, and the dashboard calls it stuck, only once its lease can't be held any more.
    assert agent_schedule.STUCK_AFTER.total_seconds() >= agent.RUN_DEADLINE + run_lease.GRACE.total_seconds()
    assert _span(agent_schedule.STUCK_AFTER) in agent_schedule.ABANDONED


def test_every_mcp_request_has_a_read_timeout(monkeypatch):
    import mcp
    import mcp.client.stdio

    made = {}

    class Session:
        def __init__(self, read, write, **kw):
            made.update(kw)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def initialize(self):
            pass

        async def list_tools(self):
            return SimpleNamespace(tools=[])

        async def call_tool(self, name, arguments):
            pass

    @asynccontextmanager
    async def stdio(params):
        yield None, None

    monkeypatch.setattr(mcp, "ClientSession", Session)
    monkeypatch.setattr(mcp.client.stdio, "stdio_client", stdio)

    async def open_it():
        async with agent._open_server() as (listed, _):
            return listed

    assert anyio.run(open_it) == []
    assert made["read_timeout_seconds"] == agent.TOOL_TIMEOUT


# --- Sol review, round 2: a run lease that outlives a connection, and bounded database work ---------

def _lease(conn):
    return conn.execute("select token, run_id from agent_run_lease").fetchone()


class Blocking(Tools):
    """A server whose first call waits until the test lets it go."""

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.reached, self.release = threading.Event(), threading.Event()

    async def call(self, name, arguments):
        self.reached.set()
        await anyio.to_thread.run_sync(lambda: self.release.wait(20))
        return await super().call(name, arguments)


def _in_thread(target):
    box = {}
    thread = threading.Thread(target=lambda: box.setdefault("out", target()), daemon=True)
    thread.start()
    return thread, box


def test_killing_a_runs_database_connections_never_lets_a_second_run_start(connect, conn):
    """Round 2, blocker 2: the run lock was a session lock, so killing that backend freed it mid-run."""
    tools = Blocking()
    since = conn.execute("select clock_timestamp()").fetchone()[0]
    first, box = _in_thread(lambda: go(connect, Script(tool_turn(use("get_pnl")), answer()), tools))
    assert tools.reached.wait(10)
    # Every connection opened since the test began, so the first run's, whatever it holds.
    conn.execute("select pg_terminate_backend(pid) from pg_stat_activity"
                 " where datname = current_database() and pid <> pg_backend_pid() and backend_start > %s", (since,))
    client = Script()
    second_id, second = go(connect, client, Tools())
    assert second.status == "skipped" and client.sent == [], "a second run started while the first was going"
    first_id = _lease(conn)[1]
    assert (second.status, second.detail) == ("skipped", f"{agent.BUSY} (agent run {first_id}).")
    assert client.sent == [] and second_id != first_id
    tools.release.set()
    first.join(20)
    assert box["out"][0] == first_id and box["out"][1].status == "skipped"
    assert _lease(conn) == (None, None)


def test_a_run_that_lost_its_lease_sends_no_more_model_requests(connect, conn):
    """Round 2, blocker 2: ownership is checked before every model request."""
    class Steals(Tools):
        async def call(self, name, arguments):
            if name == "get_pnl":
                conn.execute("update agent_run_lease set token = gen_random_uuid()")
            return await super().call(name, arguments)
    client = Script(tool_turn(use("get_pnl")), answer())
    run_id, out = go(connect, client, Steals())
    assert len(client.sent) == 1
    assert (out.status, out.detail) == ("failed", agent.LOST_LEASE.format(turn=2))
    assert stored(conn, run_id)[1] == "failed"


def test_a_run_that_lost_its_lease_never_submits(connect, conn):
    """Round 2, blocker 2: ownership is checked again just before a purchase request is sent."""
    class StealsOnSecond(Script):
        def create(self, **body):
            if len(self.sent) == 1:
                conn.execute("update agent_run_lease set token = gen_random_uuid()")
            return super().create(**body)
    tools = Tools(LIVE_TOOLS, replies={"preview_desired_state": PREVIEWED, "submit_desired_state": SENT})
    client = StealsOnSecond(preview(), tool_turn(submit()), answer("submit"))
    run_id, out = go(connect, client, tools, live=True)
    assert "submit_desired_state" not in [name for name, _ in tools.calls]
    assert out.status == "failed" and out.request_id is None and not out.submit_sent
    assert out.detail == agent.LOST_LEASE_SUBMIT


def test_an_expired_lease_is_taken_over_and_its_run_recorded(connect, conn):
    """Round 2, blocker 2: a run whose process stopped renewing its lease is failed by the next run."""
    from vending import agent_runs

    stale = agent_runs.start(conn, mode="live", model="stalled")
    conn.execute("update agent_run_lease set token = gen_random_uuid(), run_id = %s, taken_at = now() - interval '2 hours',"
                 " renewed_at = now() - interval '1 hour', expires_at = now() - interval '1 minute',"
                 " hard_until = now() + interval '1 hour'", (stale,))
    run_id, out = go(connect, Script(answer()), Tools())
    assert out.status == "skipped" and run_id != stale
    status, detail = conn.execute("select status, detail from agent_runs where id = %s", (stale,)).fetchone()
    assert status == "failed" and detail.startswith("Stopped: its run lease expired")
    assert _lease(conn) == (None, None)


def test_a_run_blocked_in_the_database_ends_and_lets_go(connect, conn, schema_url, monkeypatch):
    """Round 2, major 4: behind an exclusive lock on agent_runs, a 50 ms run held the run lock past 500 ms."""
    from tests.conftest import open_in

    monkeypatch.setattr(agent, "DB_TIMEOUT", 0.3, raising=False)
    with open_in(*schema_url) as other:
        other.execute("begin")
        other.execute("lock table agent_runs in access exclusive mode")
        thread, box = _in_thread(lambda: go(connect, Script(answer()), Tools(), deadline=0.05))
        thread.join(5)
        blocked = thread.is_alive()
        other.execute("rollback")
    thread.join(20)
    assert not blocked, "the run waited on the database past its timeouts"
    run_id, out = box["out"]
    assert run_id is None and out.status == "failed" and "couldn't be recorded" in out.detail
    assert _lease(conn) == (None, None)


def test_every_database_call_of_a_run_has_a_time_limit(connect, schema_url):
    bounded = agent._bounded(connect, 1.5)
    with bounded() as c:
        assert c.execute("select current_setting('statement_timeout'), current_setting('lock_timeout')").fetchone() \
            == ("1500ms", "1500ms")


# --- Sol review, round 3: ownership is checked where money is reserved, and the ending is retried ---------

def test_a_run_taken_over_after_its_lease_check_reserves_and_sends_nothing(connect, conn):
    """Round 3, blocker 2: the lease was checked before the tokens were counted and the budget reserved, so a
    run taken over in between still sent a paid request. Now the check is in the reservation's transaction."""
    from vending import run_lease

    class TakenOverWhileCounting(Script):
        def count_tokens(self, **body):
            # The run's lease lapses and another run takes it over, after the turn's own check.
            conn.execute("update agent_run_lease set expires_at = now() - interval '1 second'")
            assert isinstance(run_lease.take(conn, deadline=60), run_lease.Lease)
            return super().count_tokens(**body)
    client = TakenOverWhileCounting(answer())
    run_id, out = go(connect, client, Tools())
    assert client.sent == [], "a run that lost its lease sent a paid request"
    assert calls(conn) == {}, "a run that lost its lease reserved money"
    assert out.status == "failed" and out.detail.startswith(agent.LOST_LEASE.format(turn=1))
    # The run that took over recorded this one's ending; this one doesn't retry against it.
    assert out.recorded and "tries" not in out.detail
    assert stored(conn, run_id)[1] == "failed"


def test_a_paid_request_is_sent_only_with_the_lease_held_for_longer_than_it_can_take(connect, conn, schema_url):
    """Round 3, blocker 2: a lease 30 s from expiry at dispatch could be taken over mid-request. The reservation
    renews it under its row lock, in its own transaction, so it outlasts the request."""
    from tests.conftest import open_in

    seen = {}

    class NearlyExpired(Script):
        def count_tokens(self, **body):
            conn.execute("update agent_run_lease set expires_at = clock_timestamp() + interval '30 seconds'")
            return super().count_tokens(**body)

        def create(self, **body):
            with open_in(*schema_url) as other:
                seen["left"] = other.execute("select expires_at - clock_timestamp() from agent_run_lease").fetchone()[0]
            return super().create(**body)
    go(connect, NearlyExpired(answer()), Tools())
    assert seen["left"].total_seconds() >= agent.REQUEST_TIMEOUT


def test_an_ending_that_couldnt_be_recorded_is_tried_again(connect, conn, monkeypatch):
    """Round 3, major 6: one failed agent_runs.finish() left the run `running` for good."""
    from vending import agent_runs

    monkeypatch.setattr(agent, "FINISH_RETRIES", (0, 0, 0))
    real, tries = agent_runs.finish, []

    def flaky(*a, **k):
        tries.append(1)
        if len(tries) < 3:
            raise psycopg.OperationalError("connection lost")
        return real(*a, **k)
    monkeypatch.setattr(agent_runs, "finish", flaky)
    run_id, out = go(connect, Script(answer()), Tools())
    assert len(tries) == 3 and out.status == "skipped" and out.recorded
    assert stored(conn, run_id)[1] == "skipped"


def test_an_ending_that_never_lands_says_so(connect, conn, monkeypatch):
    from vending import agent_runs

    monkeypatch.setattr(agent, "FINISH_RETRIES", (0, 0))

    def down(*a, **k):
        raise psycopg.OperationalError("connection lost")
    monkeypatch.setattr(agent_runs, "finish", down)
    run_id, out = go(connect, Script(answer()), Tools())
    assert not out.recorded and "agent_runs may still say running" in out.detail
    assert conn.execute("select status from agent_runs where id = %s", (run_id,)).fetchone()[0] == "running"


def test_a_run_whose_lease_ends_before_a_request_could_finish_sends_nothing(connect, conn):
    """Round 3, blocker 2: at the lease's hard limit, a request reserved now could outlive the lease."""
    from vending import run_lease

    class AtTheLimit(Script):
        def count_tokens(self, **body):
            conn.execute("update agent_run_lease set hard_until = clock_timestamp() + interval '1 minute',"
                         " expires_at = least(expires_at, clock_timestamp() + interval '1 minute')")
            return super().count_tokens(**body)
    client = AtTheLimit(answer())
    _, out = go(connect, client, Tools())
    assert client.sent == [] and calls(conn) == {}
    assert out.status == "failed" and run_lease.NEAR_END in out.detail


# --- Sol review, round 4: a model request has a hard end, and the run's deadline is checked before paying ---

def test_a_model_request_that_never_ends_is_abandoned_while_the_lease_is_held(connect, conn, monkeypatch):
    """Round 4, finding 1: the SDK's timeout bounds each wait for bytes, not the whole request, so a reply that
    kept trickling in outlasted the lease and a second run could start beside it. The harness now gives a
    request a hard end, inside the lease, and keeps the lease while the abandoned request's thread goes on."""
    import time

    monkeypatch.setattr(agent, "REQUEST_DEADLINE", 0.5)
    release, started = threading.Event(), threading.Event()

    class Trickling(Script):
        def create(self, **body):
            started.set()
            release.wait(30)        # bytes keep coming, so no I/O timeout ever fires
            return super().create(**body)
    try:
        began = time.monotonic()
        run_id, out = go(connect, Trickling(answer()), Tools())
        assert time.monotonic() - began < 10
        assert started.is_set()
        assert out.status == "failed" and "abandoned" in out.detail
        # It may have run: kept at its worst case.
        assert conn.execute("select status, cost_usd = worst_case_usd from model_calls").fetchone() == ("error", True)
        # Still in flight, so the lease wasn't given back, and no other run starts beside it.
        assert conn.execute("select token is not null and expires_at > now() from agent_run_lease").fetchone()[0]
        second = Script(answer())
        _, other = go(connect, second, Tools())
        assert other.status == "skipped" and second.sent == []
    finally:
        release.set()


def test_a_request_is_sent_only_if_its_hard_end_falls_inside_the_lease(connect, conn, monkeypatch):
    """Round 4, finding 1: the lease is checked again just before the request goes. Here the reservation itself
    was slow, so the lease the reservation renewed would end before the request's hard end."""
    import time
    from datetime import timedelta

    from vending import run_lease

    monkeypatch.setattr(agent, "LEASE_MARGIN", timedelta(seconds=2))
    monkeypatch.setattr(agent, "REQUEST_DEADLINE", 1.5)
    real = run_lease.hold

    def slow_hold(c, token, margin):
        why = real(c, token, margin)
        time.sleep(0.8)
        return why
    monkeypatch.setattr(run_lease, "hold", slow_hold)
    client = Script(answer())
    _, out = go(connect, client, Tools())
    assert client.sent == []
    from vending import harness

    assert out.status == "failed" and harness.NEAR_END in out.detail
    # Reserved, then let go at $0: nothing was sent.
    assert conn.execute("select status, cost_usd from model_calls").fetchone() == ("refused", 0)


def test_counting_past_the_run_deadline_sends_and_reserves_nothing(connect, conn):
    """Round 4, finding 4: the run's deadline can't interrupt the thread that counts tokens, so a slow count
    went on to reserve and send a paid request after the deadline."""
    import time

    class SlowCount(Script):
        def count_tokens(self, **body):
            time.sleep(1.25)
            return super().count_tokens(**body)
    client = SlowCount(answer())
    run_id, out = go(connect, client, Tools(), deadline=1)
    assert out.status == "failed"
    assert client.sent == [] and calls(conn) == {}
    assert stored(conn, run_id)[1] == "failed"


def test_a_reservation_that_ends_past_the_run_deadline_sends_nothing(connect, conn, monkeypatch):
    """Round 4, finding 4: the deadline is checked again right before the request goes."""
    import time

    from vending import run_lease

    real = run_lease.hold

    def slow_hold(c, token, margin):
        why = real(c, token, margin)
        time.sleep(1.25)
        return why
    monkeypatch.setattr(run_lease, "hold", slow_hold)
    client = Script(answer())
    _, out = go(connect, client, Tools(), deadline=1)
    assert out.status == "failed" and client.sent == []
    assert conn.execute("select status, cost_usd from model_calls").fetchone() == ("refused", 0)


# --- One retry after a submit that ordered nothing (#217) ------------------------------

CHANGED = {"success": False, "message": "Refused: plan_changed", "plan_hash": "abc",
           "refusals": [{"code": "plan_changed", "message": "the plan now hashes to def"}]}
PREVIEWED_AGAIN = {**PREVIEWED, "plan_hash": "def"}
SUBMIT_SCHEMA = {"type": "object", "properties": {"desired": {}, "expected_plan_hash": {}}}


class InTurn(Tools):
    """Answers each tool from its own list, one reply per call; the last reply repeats."""

    async def call(self, name, arguments):
        self.calls.append((name, arguments))
        queue = self.replies.get(name, [{"success": True, "message": "ok"}])
        reply = queue.pop(0) if len(queue) > 1 else queue[0]
        return SimpleNamespace(content=[SimpleNamespace(type="text", text=json.dumps(reply))],
                               structuredContent=reply, isError=False)


def live_tools(previews, submits):
    return InTurn(LIVE_TOOLS, replies={"preview_desired_state": list(previews), "submit_desired_state": list(submits)},
                  schemas={"submit_desired_state": SUBMIT_SCHEMA})


def sent_submits(tools):
    return [args for name, args in tools.calls if name == "submit_desired_state"]


def last_result(client, request, index=0):
    """The text of a tool result sent back to the model in `request` (0-based)."""
    return client.sent[request]["messages"][-1]["content"][index]["content"]


def test_a_plan_changed_refusal_allows_one_retry_after_a_new_preview(connect, conn):
    client = Script(preview(), tool_turn(submit()), preview(id="p2"), tool_turn(submit(id="s2")),
                    answer("submit", reason="restock 15"))
    tools = live_tools([PREVIEWED, PREVIEWED_AGAIN], [CHANGED, SENT])
    run_id, out = go(connect, client, tools, live=True)
    # Each submit carries the hash of the preview just before it.
    assert sent_submits(tools) == [{"desired": PLAN, "expected_plan_hash": "abc"},
                                   {"desired": PLAN, "expected_plan_hash": "def"}]
    assert "may submit once more" in last_result(client, 2)
    assert stored(conn, run_id)[1] == "submitted" and stored(conn, run_id)[-1] == "req_9"


def test_a_second_refusal_ends_the_retries(connect, conn):
    client = Script(preview(), tool_turn(submit()), preview(id="p2"), tool_turn(submit(id="s2")),
                    preview(id="p3"), tool_turn(submit(id="s3")), answer("submit"))
    tools = live_tools([PREVIEWED, PREVIEWED_AGAIN, PREVIEWED_AGAIN], [CHANGED])
    run_id, out = go(connect, client, tools, live=True)
    assert len(sent_submits(tools)) == 2
    assert "used its one retry" in last_result(client, 4)
    assert "used its one retry" in last_result(client, 6)
    assert out.status == "failed" and "nothing was bought" in out.detail
    assert stored(conn, run_id)[1] == "failed"


def test_a_retry_waits_for_a_new_preview_in_an_earlier_turn(connect, conn):
    client = Script(preview(), tool_turn(submit()), tool_turn(submit(id="s2")),
                    tool_turn(use("preview_desired_state", {"desired": PLAN}, id="p2"), submit(id="s3")),
                    answer("submit"))
    tools = live_tools([PREVIEWED, PREVIEWED_AGAIN], [CHANGED, SENT])
    run_id, out = go(connect, client, tools, live=True)
    assert len(sent_submits(tools)) == 1
    assert "Preview again" in last_result(client, 3)
    assert "read the preview's cost" in last_result(client, 4, 1)
    assert out.status == "failed"


NOT_CONNECTED = {"success": False, "status": "not_filed", "submission": 1,
                 "message": "Couldn't connect to the bridge (ConnectionRefusedError): nothing was sent."}


def test_a_failed_connect_allows_one_retry_after_a_new_preview(connect, conn):
    client = Script(preview(), tool_turn(submit()), preview(id="p2"), tool_turn(submit(id="s2")),
                    answer("submit", reason="restock 15"))
    tools = live_tools([PREVIEWED, PREVIEWED_AGAIN], [NOT_CONNECTED, SENT])
    run_id, out = go(connect, client, tools, live=True)
    assert len(sent_submits(tools)) == 2 and "may submit once more" in last_result(client, 2)
    assert stored(conn, run_id)[1] == "submitted" and stored(conn, run_id)[-1] == "req_9"


@pytest.mark.parametrize("first", [
    {"success": False, "status": "unknown", "submission": 1,
     "message": "Sent, and no answer settles it (the bridge answered 422, and only the 201 it documents settles "
                "a request. It said: {\"error\": \"invalid lines\"})"},
    {"success": False, "status": "unknown", "submission": 1, "message": "refused",
     "refusals": [{"code": "plan_changed", "message": "a POST's reply carrying plan_changed"}]},
    {"success": False, "status": "refused", "submission": 1, "message": "The bridge refused the request (422)"},
    {"success": False, "message": "Refused", "refusals": [{"code": "below_floor", "message": "too cheap"}]},
    {"success": False, "message": "Refused", "refusals": [
        {"code": "plan_changed", "message": "moved"}, {"code": "submission_unresolved", "message": "open"}]},
], ids=["a 4xx to the POST", "a POST reply carrying plan_changed", "a status no longer sent",
        "a refusal before the POST that isn't plan_changed", "plan_changed with another refusal"])
def test_only_plan_changed_or_a_failed_connect_allows_a_retry(connect, conn, first):
    """Only our own `plan_changed` alone (no submission number) and `not_filed` (connecting failed) prove no
    byte left. Anything else ends the run's submits: when in doubt, never send twice. This is the same-run latch;
    `tests/test_submit_runs.py` sends each kind of answer through two live runs against the real server and a
    loopback bridge, and counts the POSTs across both."""
    client = Script(preview(), tool_turn(submit()), preview(id="p2"), tool_turn(submit(id="s2")), answer("submit"))
    tools = live_tools([PREVIEWED, PREVIEWED_AGAIN], [first, SENT])
    run_id, out = go(connect, client, tools, live=True)
    assert len(sent_submits(tools)) == 1 and out.status == "failed"
    assert "may submit once more" not in last_result(client, 2) and "already submitted" in last_result(client, 4)


@pytest.mark.parametrize("first", [
    {"success": False, "status": "unknown", "message": "the bridge answered 502"},
    {"success": False, "message": "Can't submit yet: no catalog"},
    {"success": True, "message": "sent, but no id"},
    SENT,
])
def test_no_reply_that_may_have_ordered_allows_another_send(connect, conn, first):
    client = Script(preview(), tool_turn(submit()), preview(id="p2"), tool_turn(submit(id="s2")), answer("skip"))
    tools = live_tools([PREVIEWED, PREVIEWED_AGAIN], [first, SENT])
    go(connect, client, tools, live=True)
    assert len(sent_submits(tools)) == 1
    assert "already submitted" in last_result(client, 4)


# --- Open submissions settled before the model starts (#217) ---------------------------

class Lookup:
    """A fake bridge that answers only `purchase_request`, from `known`; any other ID is a 404."""

    def __init__(self, known):
        self.known, self.asked = known, []

    def __call__(self):
        return self

    def purchase_request(self, request_id):
        from vending.bridge import BridgeNotFound

        self.asked.append(request_id)
        found = self.known.get(request_id, BridgeNotFound(f"404 Not Found from /{request_id}"))
        if isinstance(found, Exception):
            raise found
        return found


def open_row(conn, *, response=None, created_id=None):
    """A submission left open two hours ago: `sending` with `created_id` (its POST got a validated 201 that was
    never recorded), otherwise `unknown`, holding `response` if given."""
    from psycopg.types.json import Jsonb

    return conn.execute(
        "insert into purchase_submissions (at, plan_hash, body, status, response, created_id) values"
        " (now() - interval '2 hours', 'h', %s, %s, %s, %s) returning id",
        (Jsonb({"lines": [], "off_cycle": False}), "unknown" if created_id is None else "sending",
         None if response is None else Jsonb(response), created_id)).fetchone()[0]


LOST = {"id": "pr-lost", "status": "pending", "created_at": "2026-11-09T12:00:00Z"}


def check_steps(conn, run_id):
    return conn.execute("select content, is_error from agent_steps where run_id = %s and tool = 'check_submissions'",
                        (run_id,)).fetchall()


def test_a_live_run_settles_a_validated_201_it_never_recorded(connect, conn):
    """A row whose POST got a validated 201 (`created_id`) but was never settled is settled from the bridge's
    record of that ID. A lost reply holds none: `tests/test_submit.py::test_a_lost_reply_stays_blocked_for_later_runs`
    sends one through the submit tool, and `test_a_live_run_leaves_a_lost_reply_it_cant_tell_open` below is its
    startup check."""
    row = open_row(conn, response=LOST, created_id="pr-lost")
    bridge = Lookup({"pr-lost": LOST})
    run_id, out = go(connect, Script(answer("skip")), Tools(LIVE_TOOLS), live=True, bridge=bridge)
    assert conn.execute("select status, request_id, resolved_by from purchase_submissions where id = %s",
                        (row,)).fetchone() == ("accepted", "pr-lost", "auto-check")
    [(content, is_error)] = check_steps(conn, run_id)
    assert not is_error and json.loads(content)["submissions"][0]["status"] == "accepted"
    # Settled once: the next run has nothing to check, and the request is recorded once.
    run_id, _ = go(connect, Script(answer("skip")), Tools(LIVE_TOOLS), live=True, bridge=bridge)
    assert check_steps(conn, run_id) == [] and bridge.asked == ["pr-lost"]
    assert conn.execute("select count(*) from purchase_requests where request_id = 'pr-lost'").fetchone() == (1,)


@pytest.mark.parametrize("response", [None, LOST], ids=["a lost reply", "an ambiguous answer naming a request"])
def test_a_live_run_leaves_a_row_without_a_validated_201_open(connect, conn, response):
    row = open_row(conn, response=response)
    bridge = Lookup({"pr-lost": LOST})
    run_id, out = go(connect, Script(answer("skip")), Tools(LIVE_TOOLS), live=True, bridge=bridge)
    assert conn.execute("select status from purchase_submissions where id = %s", (row,)).fetchone() == ("unknown",)
    [(content, is_error)] = check_steps(conn, run_id)
    assert is_error and "no validated 201" in content and bridge.asked == []


def test_a_dry_run_never_checks_the_bridge(connect, conn):
    open_row(conn, response=LOST, created_id="pr-lost")
    bridge = Lookup({"pr-lost": LOST})
    go(connect, Script(answer("skip")), Tools(), bridge=bridge)
    assert bridge.asked == []


# --- The price lookup (#202 part 2) ---------------------------------------------------

AFTER_START = datetime(2026, 12, 4, 15, 0, tzinfo=timezone.utc)     # Friday 10:00 Eastern


@pytest.fixture
def fake_lookups(monkeypatch):
    """`price_search.PriceSearch` replaced: records what it was built with and asked, and answers each lookup."""
    from vending import price_search

    seen = []

    class Fake:
        def __init__(self, harness, connect, *, model, now=None):
            seen.append(("built", model, harness is not None))

        def lookup(self, arguments):
            seen.append(("lookup", arguments))
            return json.dumps({"recorded": "added primary", "price": "27.48"}), False

    monkeypatch.setattr(price_search, "PriceSearch", Fake)
    return seen


def test_a_live_run_from_the_start_looks_up_prices_in_the_agent_not_the_server(connect, conn, fake_lookups):
    client = Script(tool_turn(use("find_pack_price", {"sku": "DRPEPPER-20BOT", "store": "Amazon"})), answer())
    tools = Tools(LIVE_TOOLS)
    run_id, out = anyio.run(lambda: agent.run(live=True, connect=connect, client=client, now=lambda: AFTER_START,
                                              open_tools=tools.opener()))
    assert "find_pack_price" in [t["name"] for t in client.sent[0]["tools"]]
    assert fake_lookups == [("built", agent.DEFAULT_MODEL, True),
                            ("lookup", {"sku": "DRPEPPER-20BOT", "store": "Amazon"})]
    assert "find_pack_price" not in [name for name, _ in tools.calls]      # never sent to the MCP server
    result = client.sent[1]["messages"][-1]["content"][0]
    assert result["tool_use_id"] == "t1" and "added primary" in result["content"] and not result["is_error"]
    assert out.status == "skipped"


@pytest.mark.parametrize("live, when", [(False, AFTER_START), (True, NOW)])
def test_a_dry_run_or_a_run_before_the_start_gets_no_price_lookup(connect, conn, fake_lookups, live, when):
    client = Script(tool_turn(use("find_pack_price", {"sku": "DRPEPPER-20BOT", "store": "Amazon"})), answer())
    tools = Tools(LIVE_TOOLS)
    anyio.run(lambda: agent.run(live=live, connect=connect, client=client, now=lambda: when,
                                open_tools=tools.opener()))
    assert "find_pack_price" not in [t["name"] for t in client.sent[0]["tools"]]
    assert fake_lookups == []
    assert "There is no tool called find_pack_price" in client.sent[1]["messages"][-1]["content"][0]["content"]


@pytest.mark.parametrize("team_host", [True, False], ids=["team-database", "scratch-database"])
def test_live_agent_spend_database_fallback(conn, schema_url, monkeypatch, team_host):
    from psycopg.conninfo import conninfo_to_dict, make_conninfo

    from tests.test_replay_model import FakeAnthropic, KEY
    from vending import ledger, settings

    ledger.record(conn, "opening", 60000, "real opening", "tester", at=NOW)
    set_halted(conn, False, "test")
    url, schema = schema_url
    local_host = conninfo_to_dict(url)["host"]
    configured = make_conninfo(url, host="team-db.example" if team_host else local_host,
                               options=f"-c search_path={schema}")
    monkeypatch.setattr(settings, "_FILE", {})
    monkeypatch.setenv("DATABASE_URL", configured)
    monkeypatch.delenv("SPEND_DATABASE_URL", raising=False)
    for name in ("PGHOSTADDR", "PGSERVICE", "PGSERVICEFILE", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_CUSTOM_HEADERS"):
        monkeypatch.delenv(name, raising=False)

    real_connect = psycopg.connect

    def connect_test_server(dsn, **kwargs):
        if conninfo_to_dict(dsn).get("host") == "team-db.example":
            dsn = make_conninfo(dsn, host=local_host)
        return real_connect(dsn, **kwargs)

    monkeypatch.setattr(psycopg, "connect", connect_test_server)
    api = FakeAnthropic()
    try:
        monkeypatch.setenv("ANTHROPIC_BASE_URL", api.url)
        monkeypatch.setenv("VENDING_ANTHROPIC_API_KEY", KEY)
        api.reply = (200, "end_turn", json.dumps({"decision": "skip", "reason": "synthetic"}))
        _, outcome = anyio.run(lambda: agent.run(live=True, now=lambda: NOW,
                                               open_tools=Tools(LIVE_TOOLS).opener()))
        if team_host:
            assert len(api.posts) == 1, outcome.detail
            row, = conn.execute("select purpose, confirmed, cost_usd from model_spend").fetchall()
            assert row[:2] == ("live", True)
            assert tokens(conn) == (1, row[2] * 100)
            assert conn.execute("select count(*) from model_calls where ledger_entry is not null").fetchone() == (1,)
        else:
            assert "SPEND_DATABASE_URL" in outcome.detail
            assert not api.counts and not api.posts
            assert tokens(conn) == (0, 0)
    finally:
        api.server.shutdown()
        api.server.server_close()


def test_a_lookup_refused_for_no_credit_ends_the_run_before_another_tool_or_turn():
    """Sol, #261: two find_pack_price calls in one turn and the first says no_credit. The second isn't tried and no
    next turn is asked for: every model call would fail the same way."""
    from vending import price_search

    tried = []

    def lookup(arguments):
        tried.append(arguments["sku"])
        return json.dumps({"refused": "no_credit", "message": price_search.REASONS["no_credit"]}), True

    class OneTurn:
        spent = Decimal(0)

        def __init__(self):
            self.turns = 0

        def call(self, request, label=""):
            self.turns += 1
            return SimpleNamespace(content=[use(price_search.TOOL_NAME, {"sku": "A"}, id="a"),
                                            use(price_search.TOOL_NAME, {"sku": "B"}, id="b")],
                                   stop_reason="tool_use")

    async def no_server(name, arguments):
        raise AssertionError("no server tool is called")

    h, out = OneTurn(), agent.Outcome(status="failed", detail="")
    anyio.run(lambda: agent.converse(h, no_server, [price_search.TOOL], out, model="m", effort="low", system="s",
                                     opening="o", live=True, local_tools={price_search.TOOL_NAME: lookup}))
    assert tried == ["A"] and h.turns == 1
    assert out.status == "failed" and "no credit" in out.detail
