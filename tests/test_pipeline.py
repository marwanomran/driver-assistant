"""Unit tests with mocked Slack + mocked AI. Run: python -m pytest tests -q
(or: python tests/test_pipeline.py for a no-pytest run)."""
import asyncio
import os
import sys
import tempfile
import time

# Use a throwaway DB for tests
_tmp = tempfile.mkdtemp(prefix="da_test_")
os.environ["DA_DB"] = os.path.join(_tmp, "test.db")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import config  # noqa: E402
config.DB_PATH = os.path.join(_tmp, "test.db")

from app import ai_client, db  # noqa: E402
from app.pipeline import Pipeline  # noqa: E402
from app.prompt import DEFAULT_SYSTEM_PROMPT, DEFAULT_THREAD_PROMPT  # noqa: E402


def test_parse_thread_verdict():
    raw = """Resolved: yes
Responded by: dispatch_mary
Reasoning: Mary confirmed the load was reassigned."""
    v = ai_client.parse_thread_verdict(raw)
    assert v["resolved"] == "yes"
    assert v["responded_by"] == "dispatch_mary"
    assert "reassigned" in v["reasoning"]
    # missing/garbage output degrades gracefully (resolved != "yes" -> alert fires)
    v2 = ai_client.parse_thread_verdict("garbage")
    assert v2["resolved"] == ""
    print("parse_thread_verdict OK")


def test_parse_classification():
    raw = """Original message: tires look bad
Query type: Maintenance
Requires attention: yes
Wait 10 minutes: yes
Alert now: no
Reasoning: Tire issue needs maintenance review.
Link: https://x/p123"""
    c = ai_client.parse_classification(raw)
    assert c["query_type"] == "Maintenance"
    assert c["requires_attention"] == "yes"
    assert c["wait_10_minutes"] == "yes"
    assert c["alert_now"] == "no"
    assert "Tire" in c["reasoning"]
    print("parse_classification OK")


def test_route_action():
    base = {"requires_attention": "yes", "wait_10_minutes": "yes", "alert_now": "no"}
    assert ai_client.route_action(base, dry_run=True) == "dry-run-delayed"
    assert ai_client.route_action(base, dry_run=False) == "delayed"
    imm = dict(base, alert_now="yes")
    assert ai_client.route_action(imm, dry_run=False) == "alert"
    assert ai_client.route_action(imm, dry_run=True) == "dry-run-alert"
    none = {"requires_attention": "no", "wait_10_minutes": "no", "alert_now": "no"}
    assert ai_client.route_action(none, dry_run=False) == "log"
    print("route_action OK")


def test_db_roundtrip():
    db.init_db()
    db.set_setting("dry_run", True)
    assert db.get_setting("dry_run") is True
    db.add_channel("C123", "12345-dallas", auto_scan=1)
    assert any(c["id"] == "C123" for c in db.list_channels())
    db.mark_seen("111.222", "C123")
    assert db.is_seen("111.222")
    rid = db.log_decision("111.222", "C123", "12345-dallas", "u1",
                          "text", "link", {"query_type": "Dispatch"}, "log")
    assert rid > 0
    assert len(db.recent_decisions()) == 1
    fire = db.enqueue_delayed("111.222", {"x": 1}, 600)
    assert fire > time.time()
    assert len(db.pending_delayed()) == 1
    assert db.cancel_delayed_for_message("111.222") == 1
    print("db roundtrip OK")


def test_driver_message_filter():
    """Only driver messages — those that always start with [Driver Name] —
    are processed. A channel with a driver set matches exactly that driver;
    without one, any [Name]-prefixed message counts."""
    from app.pipeline import _is_driver_message

    # --- unit checks ---
    assert _is_driver_message({"text": "[John] engine light on"}, "John")
    assert _is_driver_message({"text": "[john] load help"}, "JOHN")  # case-insensitive
    assert not _is_driver_message({"text": "[Mary] need home time"}, "John")
    assert not _is_driver_message({"text": "morning all"}, "John")
    assert _is_driver_message({"text": "[Mary] need home time"}, "")  # any driver format
    assert _is_driver_message({"text": "[Peter] out of town"}, "")
    assert not _is_driver_message({"text": "morning all"}, "")
    assert not _is_driver_message({"text": "[]"}, "")
    assert not _is_driver_message({"text": "[ ]"}, "")
    assert not _is_driver_message({"text": ""}, "")

    db.init_db()
    db.set_setting("dry_run", True)
    db.set_setting("slack_token", "xoxb-fake")
    db.set_setting("active_provider", "strata")
    db.set_setting("providers", {"strata": {"label": "Strata (local)",
                                            "base_url": "http://127.0.0.1:1/v1",
                                            "api_key": "", "model": "m"}})

    async def fake_chat(provider_cfg, system_prompt, user_text, **kw):
        return ("Query type: Dispatch\nRequires attention: no\n"
                "Wait 10 minutes: no\nAlert now: no\n"
                "Reasoning: mock.\nLink: link")

    ai_client.chat = fake_chat

    # driver column round-trip (incl. re-add keeps existing driver)
    db.add_channel("C900", "900-john", driver="John")
    assert {c["id"]: c for c in db.list_channels()}["C900"]["driver"] == "John"
    db.add_channel("C900", "900-john")  # re-add without driver keeps it
    assert {c["id"]: c for c in db.list_channels()}["C900"]["driver"] == "John"
    assert db.set_channel_driver("C900", "") is True
    assert {c["id"]: c for c in db.list_channels()}["C900"]["driver"] == ""
    assert db.set_channel_driver("CNOPE", "x") is False

    # --- poll_once filtering ---
    import app.pipeline as pl
    real_cls = pl.SlackReadOnlyClient
    state = {"msgs": []}

    class FakeClient:
        async def history(self, cid, oldest=None, limit=50):
            return list(state["msgs"])  # newest-first, like Slack

        @staticmethod
        def permalink(cid, ts, domain=""):
            return "https://x/p"

        async def auth_test(self):
            return {"url": "https://x"}

    async def run():
        for c in db.list_channels():  # clean slate from earlier tests
            db.remove_channel(c["id"])
        pl.SlackReadOnlyClient = lambda token: FakeClient()
        try:
            p = Pipeline()

            # channel WITH driver "John": only his [John] message is processed
            state["msgs"] = [
                {"ts": "888.003", "text": "[John] engine light on", "user": "bot"},
                {"ts": "888.002", "text": "[Mary] need home time", "user": "bot"},
                {"ts": "888.001", "text": "morning all", "user": "dispatch"},
            ]
            db.add_channel("C900", "900-john", driver="John")
            n = await p.poll_once()
            assert n == 1, f"expected 1 processed, got {n}"
            decs = [d for d in db.recent_decisions() if d["channel_id"] == "C900"]
            assert len(decs) == 1 and decs[0]["text"] == "[John] engine light on"

            # channel WITHOUT driver: any [Name] message counts (2), plain skipped
            state["msgs"] = [
                {"ts": "889.003", "text": "[Mary] need home time", "user": "bot"},
                {"ts": "889.002", "text": "[Peter] out of town", "user": "bot"},
                {"ts": "889.001", "text": "morning all", "user": "dispatch"},
            ]
            db.add_channel("C901", "901-generic")
            n = await p.poll_once()
            assert n == 2, f"expected 2 processed, got {n}"
            decs = [d for d in db.recent_decisions() if d["channel_id"] == "C901"]
            assert len(decs) == 2
        finally:
            pl.SlackReadOnlyClient = real_cls

    asyncio.run(run())
    print("driver message filter OK")


def test_pipeline_process_message_mocked():
    """Full message processing with mocked AI response."""
    db.init_db()
    db.set_setting("dry_run", True)
    db.set_setting("slack_token", "xoxb-fake")
    p = Pipeline()

    async def fake_chat(provider_cfg, system_prompt, user_text, **kw):
        return ("Query type: Dispatch\nRequires attention: yes\n"
                "Wait 10 minutes: yes\nAlert now: no\n"
                "Reasoning: mock dispatch request.\nLink: link")

    ai_client.chat = fake_chat

    async def run():
        channel = {"id": "C123", "name": "12345-dallas"}
        msg = {"ts": "999.111", "text": "anyone got a load out of here?", "user": "u1"}

        class FakeClient:
            @staticmethod
            def permalink(cid, ts, domain=""):
                return f"https://x/archives/{cid}/p{ts.replace('.', '')}"

            async def auth_test(self):
                return {"url": "https://x"}

        await p.process_message(channel, msg, FakeClient)
        decs = [d for d in db.recent_decisions() if d["ts"] == "999.111"]
        assert len(decs) == 1, f"expected 1 decision for ts 999.111, got {decs}"
        assert decs[0]["action"].startswith("dry-run")
        assert decs[0]["classification"]["query_type"] == "Dispatch"
        print("pipeline process_message (mocked AI, dry-run) OK")

    asyncio.run(run())


def test_delayed_queue_fires_and_cancels():
    db.init_db()
    db.set_setting("dry_run", True)
    p = Pipeline()

    async def run():
        # --- thread verdict: resolved -> cancelled
        db.enqueue_delayed("555.222",
                           {"channel": {"id": "C9", "name": "ch"},
                            "msg": {"ts": "555.222", "text": "load issue"},
                            "link": "https://x/p555222"}, -5)

        async def resolved(payload, ts):
            return {"resolved": "yes", "responded_by": "mary", "reasoning": "fixed"}
        p._verify_thread = resolved
        await p.check_delayed_queue()
        assert db.pending_delayed() == []
        acts = [d["action"] for d in db.recent_decisions() if d["ts"] == "555.222"]
        assert "cancelled-answered" in acts, acts
        print("delayed queue cancel-on-thread-resolution OK")

        # --- thread verdict: NOT resolved -> dry-run fire logged
        db.enqueue_delayed("555.333",
                           {"channel": {"id": "C9", "name": "ch"},
                            "msg": {"ts": "555.333", "text": "still stuck"},
                            "link": "https://x/p555333"}, -5)

        async def not_resolved(payload, ts):
            return {"resolved": "no", "responded_by": "nobody", "reasoning": "no replies"}
        p._verify_thread = not_resolved
        await p.check_delayed_queue()
        assert db.pending_delayed() == []
        acts = [d["action"] for d in db.recent_decisions() if d["ts"] == "555.333"]
        assert "dry-run-fire" in acts, acts
        print("delayed queue fire-on-unresolved-thread (dry-run) OK")

        # --- AI/thread check unavailable -> fail-safe: alert fires, never cancelled
        db.enqueue_delayed("555.444",
                           {"channel": {"id": "C9", "name": "ch"},
                            "msg": {"ts": "555.444", "text": "fallback case"},
                            "link": ""}, -5)

        async def unavailable(payload, ts):
            return None

        p._verify_thread = unavailable
        await p.check_delayed_queue()
        assert db.pending_delayed() == []
        acts = [d["action"] for d in db.recent_decisions() if d["ts"] == "555.444"]
        assert "dry-run-fire" in acts, acts
        print("delayed queue fail-safe fire when AI unavailable OK")

    asyncio.run(run())


def test_timing_settings():
    """Scan interval / wait window / message cap are clamped and fallback-safe."""
    db.init_db()
    p = Pipeline()
    db.set_setting("poll_interval_seconds", 2)
    assert p.poll_interval() == 5            # clamped to minimum
    db.set_setting("poll_interval_seconds", 99999)
    assert p.poll_interval() == 3600         # clamped to maximum
    db.set_setting("poll_interval_seconds", 45)
    assert p.poll_interval() == 45           # normal value passes through
    db.set_setting("delay_minutes", "garbage")
    assert p.delay_minutes() == 10           # bad value -> default
    db.set_setting("delay_minutes", 0)
    assert p.delay_minutes() == 1            # clamped to minimum
    db.set_setting("max_messages_per_poll", 0)
    assert p.max_messages_per_poll() == 1    # clamped to minimum
    print("timing settings clamp/fallback OK")


def test_cloud_providers_registered():
    """DeepSeek/Kimi/Qwen are registered as OpenAI-compatible cloud providers,
    and the startup merge adds them to existing installs without clobbering
    user edits."""
    from app.config import DEFAULT_PROVIDERS
    from app.server import _merge_default_providers

    for name in ("deepseek", "kimi", "qwen", "claude"):
        cfg = DEFAULT_PROVIDERS[name]
        assert cfg["base_url"].startswith("https://")
        assert cfg["api_key"] == ""   # key is pasted in Settings; none hardcoded
        assert cfg["model"]

    # Simulate an existing install: user customized strata, cloud not present yet
    db.init_db()
    db.set_setting("providers", {"strata": {"label": "Strata (local)",
                                            "base_url": "http://10.0.0.5:9999/v1",
                                            "api_key": "user-edited",
                                            "model": "my-model"}})
    _merge_default_providers()
    saved = db.get_setting("providers")
    assert set(saved) == {"strata", "lmstudio", "openjev", "deepseek",
                          "kimi", "qwen", "claude"}
    # User edit preserved; new providers added
    assert saved["strata"]["base_url"] == "http://10.0.0.5:9999/v1"
    assert saved["strata"]["model"] == "my-model"
    assert saved["deepseek"]["base_url"].startswith("https://api.deepseek.com")
    assert saved["claude"]["base_url"].startswith("https://api.anthropic.com")
    assert saved["openjev"]["kind"] == "decision"   # decision-model route
    # Idempotent
    _merge_default_providers()
    assert db.get_setting("providers")["strata"]["model"] == "my-model"
    print("cloud provider seed/merge OK")


def test_decision_classification_and_routing():
    """System One answers -> classification dict -> same alert/delay/log routing."""
    answers = {
        "requires_attention": {"noul": 0.9},
        "wait_10_minutes": {"noul": 0.8},
        "alert_now": {"noul": 0.1},
        "query_type": {"choice": "Maintenance",
                       "probabilities": {"Maintenance": 0.7, "Dispatch": 0.2},
                       "confidence": 0.7},
        "urgency": {"score": 1.5},
    }
    cls = ai_client.classification_from_answers(answers, "msg", {})
    assert cls["requires_attention"] == "yes"
    assert cls["wait_10_minutes"] == "yes"
    assert cls["alert_now"] == "no"
    assert cls["query_type"] == "Maintenance"
    assert cls["probabilities"]["requires_attention"] == 0.9
    assert ai_client.route_action(cls, dry_run=True) == "dry-run-delayed"

    # alert_now above threshold -> alert route
    answers["alert_now"] = {"noul": 0.9}
    cls2 = ai_client.classification_from_answers(answers, "msg", {"alert_now": 0.5})
    assert cls2["alert_now"] == "yes"
    assert ai_client.route_action(cls2, dry_run=False) == "alert"

    # urgency-based escalation: attention needed + score >= level -> forced alert
    answers["alert_now"] = {"noul": 0.1}
    cls3 = ai_client.classification_from_answers(
        answers, "msg", {"urgency_alert_level": 1.0, "requires_attention": 0.5})
    assert cls3["alert_now"] == "yes"

    # low probabilities -> log route
    low = {"requires_attention": {"noul": 0.2}, "wait_10_minutes": {"noul": 0.1},
           "alert_now": {"noul": 0.05}, "query_type": {"choice": "Other"}}
    cls4 = ai_client.classification_from_answers(low, "msg", {})
    assert cls4["requires_attention"] == "no"
    assert ai_client.route_action(cls4, dry_run=True) == "dry-run-log"
    print("decision classification/routing OK")


def test_decision_verdict():
    """Thread re-check answers -> resolved yes/no against threshold."""
    assert ai_client.verdict_from_answers({"resolved": {"noul": 0.8}}, {})["resolved"] == "yes"
    assert ai_client.verdict_from_answers({"resolved": {"noul": 0.2}},
                                          {"resolved": 0.5})["resolved"] == "no"
    assert ai_client.verdict_from_answers({}, None)["resolved"] == "no"  # missing -> "no"
    print("decision verdict OK")


def test_decisions_client_validation_and_concurrency():
    """Bad questions rejected before any HTTP; concurrency defaults to 1."""
    # invalid question type -> AIError, no network call made
    try:
        asyncio.run(ai_client.decisions(
            {"base_url": "http://127.0.0.1:1/v1", "model": "m"},
            "state", {"bad": {"type": "text", "instructions": "x"}}))
        raise AssertionError("expected AIError for invalid question type")
    except ai_client.AIError as e:
        assert "invalid type" in str(e)
    # missing instructions -> AIError
    try:
        asyncio.run(ai_client.decisions(
            {"base_url": "http://127.0.0.1:1/v1", "model": "m"},
            "state", {"q": {"type": "noul"}}))
        raise AssertionError("expected AIError for missing instructions")
    except ai_client.AIError as e:
        assert "instructions" in str(e)
    # concurrency default and per-endpoint semaphore reuse
    assert ai_client._provider_concurrency({}) == 1
    assert ai_client._provider_concurrency({"concurrency": "garbage"}) == 1
    assert ai_client._provider_concurrency({"concurrency": 4}) == 4
    s1 = ai_client._semaphore("k|1", 1)
    assert s1 is ai_client._semaphore("k|1", 1)          # same key -> same semaphore
    assert s1 is not ai_client._semaphore("k|2", 1)      # different key -> new one
    print("decisions client validation + concurrency OK")


def test_pipeline_decision_mode_mocked():
    """Decision provider end-to-end: typed questions -> probabilities -> routing."""
    import app.pipeline as pipeline_mod
    from app.prompt import DEFAULT_DECISION_QUESTIONS

    db.init_db()
    db.set_setting("dry_run", True)
    db.set_setting("slack_token", "xoxb-fake")
    db.set_setting("active_provider", "openjev")
    db.set_setting("providers", {"openjev": {"label": "OpenJev", "kind": "decision",
                                             "base_url": "http://127.0.0.1:1/v1",
                                             "api_key": "lmstudio", "model": "openjev"}})
    db.set_setting("loading", {"openjev": {"concurrency": 1}})
    p = Pipeline()

    async def fake_decisions(provider_cfg, state, questions, **kw):
        # the typed default questions must reach the client unchanged
        assert questions["requires_attention"]["type"] == "noul"
        assert questions["query_type"]["type"] == "choice"
        assert "grinding" in state or "ELD" in state or "message" in state.lower()
        return {
            "requires_attention": {"noul": 0.95},
            "wait_10_minutes": {"noul": 0.85},
            "alert_now": {"noul": 0.05},
            "query_type": {"choice": "ELD", "probabilities": {"ELD": 0.8},
                           "confidence": 0.8},
            "urgency": {"score": 2.0},
        }

    orig = pipeline_mod._ai_decisions
    pipeline_mod._ai_decisions = fake_decisions

    async def run():
        channel = {"id": "C123", "name": "eld-channel"}
        msg = {"ts": "888.333", "text": "my ELD logged me off duty by mistake",
               "user": "u9"}

        class FakeClient:
            @staticmethod
            def permalink(cid, ts, domain=""):
                return f"https://x/archives/{cid}/p{ts.replace('.', '')}"

            async def auth_test(self):
                return {"url": "https://x"}

        await p.process_message(channel, msg, FakeClient)
        decs = [d for d in db.recent_decisions() if d["ts"] == "888.333"]
        assert len(decs) == 1, f"expected 1 decision for ts 888.333, got {decs}"
        assert decs[0]["action"] == "dry-run(delayed)"
        c = decs[0]["classification"]
        assert c["query_type"] == "ELD"
        assert c["requires_attention"] == "yes"
        assert c["probabilities"]["requires_attention"] == 0.95

    try:
        asyncio.run(run())
    finally:
        pipeline_mod._ai_decisions = orig
    print("pipeline decision-mode routing OK")


def test_no_write_methods_exist():
    """Guard: Slack client must not contain any post/send capability."""
    from app import slack_client
    src = open(slack_client.__file__, encoding="utf-8").read().lower()
    forbidden = ["chat.postMessage", "postmessage", "chat_post", "messages.create"]
    for f in forbidden:
        assert f not in src, f"Slack client contains write method {f!r}"
    # Only read endpoints allowed
    assert "conversations.history" in src
    assert "conversations.list" in src
    assert "conversations.replies" in src
    assert "auth.test" in src
    print("read-only guard OK")


def test_writer_requires_explicit_approval():
    """SlackWriter must refuse to be constructed without allow_write."""
    from app.slack_writer import SlackWriter
    try:
        SlackWriter("xoxb-fake")  # no allow_write
        raise AssertionError("SlackWriter constructed without approval!")
    except PermissionError:
        pass
    w = SlackWriter("xoxb-fake", allow_write=True)  # explicit approval works
    assert w is not None
    print("writer approval gate OK")


def test_session_fallback():
    """SlackReadOnlyClient falls back to the captured browser session
    when the token lacks scopes, then skips the token on later calls."""
    import httpx
    from app import slack_client

    slack_client.clear_session()
    seen = []

    def handler(request):
        seen.append(request.headers)
        auth = request.headers.get("Authorization", "")
        if "xoxc-" in auth:
            return httpx.Response(200, json={"ok": True,
                                           "channels": [{"id": "C1"}]})
        return httpx.Response(200, json={"ok": False,
                                         "error": "missing_scope"})

    transport = httpx.MockTransport(handler)
    slack_client.set_session("xoxc-test123", "d-testcookie",
                             "https://x.slack.com")
    client = slack_client.SlackReadOnlyClient("xoxp-test")

    async def run():
        async with httpx.AsyncClient(transport=transport, timeout=5) as c:
            data = await client._call_method(c, "conversations.list", {})
            assert data["ok"]
            assert client.used_session is True
            assert len(seen) == 2
            assert seen[0]["Authorization"] == "Bearer xoxp-test"
            assert seen[0].get("Cookie") is None
            assert seen[1]["Authorization"] == "Bearer xoxc-test123"
            assert seen[1]["Cookie"] == "d=d-testcookie"
            # next call skips the token attempt entirely
            await client._call_method(c, "conversations.list", {})
            assert len(seen) == 3
            assert seen[2]["Authorization"] == "Bearer xoxc-test123"

        # no session configured -> missing_scope raises
        slack_client.clear_session()
        client2 = slack_client.SlackReadOnlyClient("xoxp-test")
        async with httpx.AsyncClient(transport=transport, timeout=5) as c:
            try:
                await client2._call_method(c, "conversations.list", {})
                raise AssertionError("expected RuntimeError")
            except RuntimeError as e:
                assert str(e) == "missing_scope"

        # empty token allowed when a session exists; ValueError otherwise
        slack_client.set_session("xoxc-a", "d-b", "")
        client3 = slack_client.SlackReadOnlyClient("")
        assert client3.used_session is False
        slack_client.clear_session()
        try:
            slack_client.SlackReadOnlyClient("")
            raise AssertionError("expected ValueError")
        except ValueError:
            pass
        print("session fallback OK")

    asyncio.run(run())


def test_alert_crud_and_prune():
    """Alerts persist unacked; ack/clear/prune behave as the UI expects."""
    db.init_db()
    db.clear_alerts()
    assert db.unacked_count() == 0

    a1 = db.create_alert("immediate", "Urgent load", "body 1",
                         link="https://x/p1", channel_id="C1", channel_name="ch1")
    a2 = db.create_alert("delayed-fire", "Stuck thread", "body 2",
                         channel_id="C2", channel_name="ch2")
    assert a1 > 0 and a2 > 0
    assert db.unacked_count() == 2

    alerts = db.list_alerts()
    assert len(alerts) == 2
    assert alerts[0]["id"] == a2          # newest first
    assert alerts[0]["ack"] == 0

    assert db.acknowledge_alert(a1) is True
    assert db.acknowledge_alert(a1) is False   # already acked
    assert db.unacked_count() == 1

    assert db.acknowledge_all_alerts() == 1
    assert db.unacked_count() == 0
    assert all(a["ack"] == 1 for a in db.list_alerts())

    # prune: only alerts older than the window are removed
    con = db._conn()
    con.execute("UPDATE alerts SET created_at = ? WHERE id = ?",
                (time.time() - 120, a1))
    con.commit()
    con.close()
    assert db.prune_old_alerts(60) == 1
    remaining = [a["id"] for a in db.list_alerts()]
    assert a1 not in remaining and a2 in remaining

    assert db.clear_alerts() == 1
    assert db.list_alerts() == []
    print("alert CRUD + prune OK")


def test_pipeline_persists_alerts():
    """Both dry-run fire paths persist alerts (immediate + delayed-fire)."""
    db.init_db()
    db.clear_alerts()
    db.set_setting("dry_run", True)
    db.set_setting("slack_token", "xoxb-fake")
    # earlier tests may have left openjev active; force a chat provider
    db.set_setting("active_provider", "strata")
    db.set_setting("providers", {"strata": {"label": "Strata (local)",
                                            "base_url": "http://127.0.0.1:1/v1",
                                            "api_key": "", "model": "m"}})
    p = Pipeline()

    async def fake_chat(provider_cfg, system_prompt, user_text, **kw):
        return ("Query type: Dispatch\nRequires attention: yes\n"
                "Wait 10 minutes: no\nAlert now: yes\n"
                "Reasoning: urgent.\nLink: link")

    ai_client.chat = fake_chat

    async def run():
        channel = {"id": "C123", "name": "12345-dallas"}
        msg = {"ts": "777.555", "text": "urgent help needed", "user": "u1"}

        class FakeClient:
            @staticmethod
            def permalink(cid, ts, domain=""):
                return f"https://x/archives/{cid}/p{ts.replace('.', '')}"

            async def auth_test(self):
                return {"url": "https://x"}

        await p.process_message(channel, msg, FakeClient)
        alerts = db.list_alerts()
        assert len(alerts) == 1, f"expected 1 persisted alert, got {alerts}"
        # dry-run ON -> persisted as a "dry-run" alert (live mode uses
        # "immediate" after a successful post)
        assert alerts[0]["kind"] == "dry-run"
        assert alerts[0]["channel_id"] == "C123"
        assert alerts[0]["link"].startswith("https://x/")
        assert alerts[0]["ack"] == 0
        assert db.unacked_count() == 1

        # delayed-fire path persists an alert too
        db.enqueue_delayed("777.666",
                           {"channel": {"id": "C123", "name": "12345-dallas"},
                            "msg": {"ts": "777.666", "text": "still stuck"},
                            "link": "https://x/p777666"}, -5)

        async def not_resolved(payload, ts):
            return {"resolved": "no", "responded_by": "", "reasoning": "no replies"}
        p._verify_thread = not_resolved
        await p.check_delayed_queue()
        alerts = db.list_alerts()
        assert len(alerts) == 2, f"expected 2 persisted alerts, got {alerts}"
        assert all(a["kind"] == "dry-run" for a in alerts)
        assert db.unacked_count() == 2
        print("pipeline alert persistence (immediate + delayed-fire) OK")

    asyncio.run(run())


def test_delayed_post_retry_cap():
    """Failed alert posts are retried at most MAX_POST_ATTEMPTS times, then
    marked 'failed' instead of looping forever (re-running the AI check)."""
    from app.pipeline import MAX_POST_ATTEMPTS
    db.init_db()
    p = Pipeline()
    db.set_setting("dry_run", False)
    db.set_setting("alert_channel", "C_ALERTS")
    db.enqueue_delayed("777.111",
                       {"channel": {"id": "C7", "name": "ch"},
                        "msg": {"ts": "777.111", "text": "post will fail"},
                        "link": ""}, -5)

    async def run():
        async def not_resolved(payload, ts):
            return {"resolved": "no", "responded_by": "nobody", "reasoning": "none"}

        async def post_fail(text):
            return (False, "simulated post failure")

        p._verify_thread = not_resolved
        p.send_alert = post_fail
        for _ in range(MAX_POST_ATTEMPTS - 1):
            await p.check_delayed_queue()
            assert len(db.pending_delayed()) == 1, \
                "item should stay pending while retries remain"
        await p.check_delayed_queue()
        assert db.pending_delayed() == [], "item should be given up after the cap"
        con = db._conn()
        row = con.execute(
            "SELECT status, attempts FROM delayed_queue WHERE message_ts='777.111'"
        ).fetchone()
        con.close()
        assert row["status"] == "failed", row["status"]
        assert row["attempts"] == MAX_POST_ATTEMPTS
        # the alert itself must NOT be lost: it is persisted for manual send
        failed = [a for a in db.list_alerts(100) if a["message_ts"] == "777.111"]
        assert failed, "failed post must still persist an alert for manual send"
        assert failed[0]["kind"] == "post-failed", failed[0]["kind"]

    asyncio.run(run())
    print("delayed post retry cap OK")


def test_driver_name_extraction_and_auto_add():
    """Driver-channel names -> driver names, and auto-add behaviour."""
    from app.channel_names import extract_driver_name, is_driver_channel_name

    assert is_driver_channel_name("22933_tymir-dewitt-au")
    assert not is_driver_channel_name("__driver-issues2")
    assert not is_driver_channel_name("Add external people")
    # only EXACTLY 5 leading digits count as driver channels
    assert not is_driver_channel_name("2024-warehouse-notes")    # 4 digits
    assert not is_driver_channel_name("229331_tymir-dewitt-au")  # 6 digits
    assert is_driver_channel_name("25929")                       # 5 digits alone
    # real names from the workspace scrape
    assert extract_driver_name("22933_tymir-dewitt-au") == "Tymir Dewitt"
    assert extract_driver_name("25929-christopher-holman-au") == "Christopher Holman"
    assert extract_driver_name("25668_ronnie-lanier-au9+") == "Ronnie Lanier"
    assert extract_driver_name("24561_andre-crisler-amngs") == "Andre Crisler"
    assert extract_driver_name("27360_joseph-kiarie-ch") == "Joseph Kiarie"
    assert extract_driver_name("24704_zhier-johnson-amongus") == "Zhier Johnson"
    # no trailing code -> everything kept; long words are not codes
    assert extract_driver_name("12345_john-doe") == "John Doe"
    assert extract_driver_name("10-fed-franchiseestimated") == "Fed Franchiseestimated"
    assert extract_driver_name("") == ""

    db.init_db()
    from app.server import _auto_add_channels
    chans = [
        {"id": "C1TEST00001", "name": "22933_tymir-dewitt-au"},
        {"id": "C1TEST00002", "name": "__driver-issues2"},   # not numeric -> skipped
        {"id": "C1TEST00003", "name": "25929-christopher-holman-au"},
        {"id": "C1TEST00004", "name": "2024-warehouse-notes"},  # 4 digits -> skipped
    ]
    added = _auto_add_channels(chans)
    assert added == 2
    by_id = {c["id"]: c for c in db.list_channels()}
    assert by_id["C1TEST00001"]["driver"] == "Tymir Dewitt"
    assert by_id["C1TEST00001"]["auto_scan"] == 1
    assert by_id["C1TEST00003"]["driver"] == "Christopher Holman"
    assert "C1TEST00002" not in by_id
    assert "C1TEST00004" not in by_id

    # a manually configured driver name survives a re-import
    db.set_channel_driver("C1TEST00001", "Tymir DeWitt (manual)")
    _auto_add_channels(chans)
    by_id = {c["id"]: c for c in db.list_channels()}
    assert by_id["C1TEST00001"]["driver"] == "Tymir DeWitt (manual)"
    print("driver-name extraction + auto-add OK")


def test_thinking_context_and_prompts():
    """New prompt content, thinking toggle, recent-message context injection."""
    from app import prompt as P
    sp = P.DEFAULT_SYSTEM_PROMPT
    assert "Driver rep" in sp and "Dispatch" in sp and "Maintenance" in sp and "ELD" in sp
    assert "Marwan" in sp
    assert "8 AM" in sp                      # business-hours rule
    assert "full Slack thread" in sp         # thread context is promised
    assert "ALREADY been answered" in sp     # handled thread => no action
    tp = P.DEFAULT_THREAD_PROMPT
    assert "any response" in tp.lower()       # any non-driver response cancels
    assert "newer top-level" in tp.lower()    # re-check also scans newer channel msgs
    assert "afterhours" in tp.lower()         # holding statements excepted
    assert "not working right now" in tp.lower()  # the holding-statement example
    assert "other messages in its thread" in tp.lower()

    db.init_db()
    db.set_setting("dry_run", True)
    db.set_setting("slack_token", "xoxb-fake")
    db.set_setting("thinking", True)
    db.set_setting("thinking_effort", "medium")  # earlier tests may change it

    captured: dict = {}

    async def fake_chat(provider_cfg, system_prompt, user_text, **kw):
        captured["sp"] = system_prompt
        captured["ut"] = user_text
        out = kw.get("out")
        if out is not None:
            out["thinking"] = "step 1: driver is complaining about hometime"
        return ("Query type: Driver rep\nRequires attention: yes\n"
                "Wait 10 minutes: no\nAlert now: yes\n"
                "Reasoning: hometime complaint.\nLink: link")

    ai_client.chat = fake_chat
    p = Pipeline()

    class FakeClient:
        async def history(self, cid, oldest=None, limit=50):
            return [  # newest-first, like Slack
                {"ts": "999.111", "text": "[Mike] why am I still not home?"},
                {"ts": "999.110", "text": "dispatch here"},
                {"ts": "999.109", "text": "[Mike] I called twice"},
            ]

        @staticmethod
        def permalink(cid, ts, domain=""):
            return "https://x/p"

        async def auth_test(self):
            return {"url": "https://x"}

    async def run():
        from app.activity import feed
        channel = {"id": "C777", "name": "777-mike"}
        msg = {"ts": "999.111", "text": "[Mike] why am I still not home?", "user": "u1"}
        await p.process_message(channel, msg, FakeClient())
        # thinking directive appended when toggle ON
        assert "Think carefully step by step" in captured["sp"]
        # context block present; target message NOT in the context section
        assert "LATEST MESSAGE" in captured["ut"]
        assert "RECENT CHANNEL MESSAGES" in captured["ut"]
        ctx_part = captured["ut"].split("RECENT CHANNEL MESSAGES")[1]
        assert "dispatch here" in ctx_part and "[Mike] I called twice" in ctx_part
        assert "[Mike] why am I still not home?" not in ctx_part
        # model thinking captured INTO the message bubble (one bubble per
        # message, updated in place — not a flat feed line)
        bub = next((b for b in feed.bubbles_snapshot()
                    if b["key"] == "C777:999.111"), None)
        assert bub, f"no bubble for the driver message: {feed.bubbles_snapshot()}"
        assert "step 1" in bub.get("thinking", ""), bub.get("thinking")
        # bubble carries the classification result and a dry-run outcome
        assert bub.get("result", {}).get("query_type"), bub.get("result")
        assert bub.get("status") == "dryrun", bub.get("status")
        assert "ALERT NOW" in bub.get("outcome", ""), bub.get("outcome")
        # hometime complaint -> alert now -> dry-run(alert)
        decs = [d for d in db.recent_decisions() if d["ts"] == "999.111"]
        assert decs and decs[0]["action"] == "dry-run(alert)"
        # effort level deepens/shallows the directive
        db.set_setting("thinking_effort", "high")
        await p.process_message(
            channel, {"ts": "999.113", "text": "[Mike] any update?", "user": "u1"},
            FakeClient())
        assert "exhaustively" in captured["sp"], captured["sp"]
        db.set_setting("thinking_effort", "low")
        await p.process_message(
            channel, {"ts": "999.114", "text": "[Mike] still waiting", "user": "u1"},
            FakeClient())
        assert "Think briefly" in captured["sp"], captured["sp"]
        db.set_setting("thinking_effort", "medium")  # restore for later tests
        # toggle OFF -> no directive
        db.set_setting("thinking", False)
        await p.process_message(
            channel, {"ts": "999.112", "text": "[Mike] still nothing", "user": "u1"},
            FakeClient())
        assert "Think carefully step by step" not in captured["sp"]
        print("thinking toggle + context injection + prompt content OK")

    asyncio.run(run())


def test_driver_rep_name():
    """The configured driver-rep name replaces the legacy hard-coded name in
    the prompts sent to the AI and is appended at the end. Blank = as saved."""
    from app import pipeline as PL
    from app import prompt as P

    db.init_db()
    db.set_setting("system_prompt", P.DEFAULT_SYSTEM_PROMPT)
    db.set_setting("decision_questions", P.DEFAULT_DECISION_QUESTIONS)

    db.set_setting("driver_rep_name", "Sara")
    sp = PL.Pipeline.system_prompt()
    assert "Marwan" not in sp                          # legacy name swapped
    assert "Sara" in sp                                # configured name present
    assert sp.rstrip().endswith("alerted on immediately.")  # appended at end
    q = PL._decision_questions_with_rep("decision_questions",
                                        P.DEFAULT_DECISION_QUESTIONS)
    for k in ("wait_10_minutes", "alert_now"):
        assert "Marwan" not in q[k]["instructions"]
        assert "Sara" in q[k]["instructions"]
    # questions that never mention the rep stay untouched
    assert "Sara" not in q["requires_attention"]["instructions"]

    db.set_setting("driver_rep_name", "")
    sp2 = PL.Pipeline.system_prompt()
    assert sp2 == P.DEFAULT_SYSTEM_PROMPT              # blank => exactly as saved
    q2 = PL._decision_questions_with_rep("decision_questions",
                                         P.DEFAULT_DECISION_QUESTIONS)
    assert "Marwan" in q2["alert_now"]["instructions"]
    db.set_setting("driver_rep_name", "")              # leave clean for later tests
    print("driver-rep-name swap + append OK")


def test_bubble_lifecycle():
    """One bubble per message: created at detection, updated IN PLACE as the
    stages land, replayed as complete snapshots; sound stays transient."""
    from app.activity import feed

    async def run():
        channel = {"id": "C500", "name": "500-anna"}
        msg = {"ts": "500.001", "text": "[Anna] where is my load?", "user": "u9"}

        async def fake_chat(provider_cfg, system_prompt, user_text, **kw):
            return ("Query type: Dispatch\nRequires attention: yes\n"
                    "Wait 10 minutes: yes\nAlert now: no\n"
                    "Reasoning: scheduling question.\nLink: link")

        class FakeClient:
            async def history(self, cid, oldest=None, limit=50):
                return []

            @staticmethod
            def permalink(cid, ts, domain=""):
                return "https://x/p500001"

            async def auth_test(self):
                return {"url": "https://x"}

        db.init_db()
        db.set_setting("dry_run", True)
        db.set_setting("thinking", False)
        await feed.clear_persisted()  # module singleton — start from a clean store
        orig_chat = ai_client.chat
        ai_client.chat = fake_chat
        p = Pipeline()
        try:
            await p.process_message(channel, msg, FakeClient())
        finally:
            ai_client.chat = orig_chat

        snaps = feed.bubbles_snapshot()
        assert len(snaps) == 1, f"expected exactly 1 bubble, got {snaps}"
        b = snaps[0]
        assert b["key"] == "C500:500.001"
        assert b["text"] == "[Anna] where is my load?"
        assert b["channel_name"] == "500-anna"
        assert b["created"] == 500.001  # the message's own Slack timestamp
        # wait -> dry-run(delayed): filled in place, still ONE bubble
        assert b["status"] == "dryrun", b["status"]
        assert "wait" in b.get("outcome", ""), b.get("outcome")
        assert b.get("result", {}).get("query_type") == "Dispatch"
        # sound is a transient broadcast flag — never stored in the bubble,
        # so history replay can never re-beep
        assert "sound" not in b

        # a later update merges into the SAME bubble, never appends a new one
        await feed.update_bubble("C500:500.001", status="done", outcome="all set")
        snaps = feed.bubbles_snapshot()
        assert len(snaps) == 1, f"update must not create a second bubble: {snaps}"
        assert snaps[0]["status"] == "done"
        assert snaps[0]["outcome"] == "all set"
        print("bubble lifecycle (create -> in-place update -> snapshot) OK")

    asyncio.run(run())


def test_default_sound():
    """Bundled default alert sound + custom precedence + revert on delete."""
    from app import server

    # bundled default exists and is a valid WAV
    assert os.path.exists(server.DEFAULT_SOUND_PATH), "bundled default_alert.wav missing"
    with open(server.DEFAULT_SOUND_PATH, "rb") as f:
        head = f.read(12)
    assert head[:4] == b"RIFF" and head[8:12] == b"WAVE"

    tmp = tempfile.mkdtemp(prefix="da_sound_")
    real_data = config.DATA_DIR
    config.DATA_DIR = tmp
    try:
        # no custom sound -> falls back to the bundled default
        assert server._sound_path() == server.DEFAULT_SOUND_PATH
        # a custom upload takes precedence
        custom = os.path.join(tmp, "alert_sound.mp3")
        with open(custom, "wb") as f:
            f.write(b"fake")
        assert server._sound_path() == custom
        # delete removes ONLY the custom sound; default takes over again
        res = asyncio.run(server.delete_sound())
        assert res == {"ok": True, "removed": True}
        assert not os.path.exists(custom)
        assert server._sound_path() == server.DEFAULT_SOUND_PATH
        print("default alert sound fallback OK")
    finally:
        config.DATA_DIR = real_data


def test_alert_sound_loop_setting():
    """Loop-until-acknowledged: default ON, toggle persists, and re-seeding
    (startup / reset) never clobbers the user's choice."""
    from app import server

    db.init_db()
    # unset on a fresh install -> seeded ON
    server._seed_defaults()
    assert db.get_setting("alert_sound_loop") is True

    # exposed by GET /api/settings
    s = asyncio.run(server.get_settings())
    assert s["alert_sound_loop"] is True

    # toggle OFF via POST /api/settings -> persists
    res = asyncio.run(server.update_settings({"alert_sound_loop": False}))
    assert res["ok"] is True
    assert db.get_setting("alert_sound_loop") is False
    s = asyncio.run(server.get_settings())
    assert s["alert_sound_loop"] is False

    # re-seeding never overwrites the user's OFF choice
    server._seed_defaults()
    assert db.get_setting("alert_sound_loop") is False

    # leave the test DB in the default state
    asyncio.run(server.update_settings({"alert_sound_loop": True}))
    print("alert sound loop setting (default ON, persists) OK")


def test_alert_post_toggle():
    """'Post alerts to Slack' toggle: default ON; OFF = sound-only mode where
    alerts still fire locally (persisted, unacked, alarm) but nothing posts."""
    from app import server
    from app.pipeline import Pipeline

    db.init_db()
    db.clear_alerts()

    # default: posting ON (unset -> True everywhere)
    con = db._conn()
    con.execute("DELETE FROM settings WHERE key='alert_post_enabled'")
    con.commit()
    con.close()
    assert Pipeline.alert_post_enabled() is True
    s = asyncio.run(server.get_settings())
    assert s["alert_post_enabled"] is True

    # toggle OFF via POST /api/settings -> persists
    res = asyncio.run(server.update_settings({"alert_post_enabled": False}))
    assert res["ok"] is True
    assert Pipeline.alert_post_enabled() is False
    s = asyncio.run(server.get_settings())
    assert s["alert_post_enabled"] is False

    # sound-only mode: both fire paths persist 'sound-only' alerts and
    # never call send_alert
    db.set_setting("dry_run", False)
    db.set_setting("slack_token", "xoxb-fake")
    db.set_setting("active_provider", "strata")
    db.set_setting("providers", {"strata": {"label": "Strata (local)",
                                            "base_url": "http://127.0.0.1:1/v1",
                                            "api_key": "", "model": "m"}})
    p = Pipeline()
    posts = []

    async def spy(text):
        posts.append(text)
        return (True, "posted")
    p.send_alert = spy

    async def fake_chat(provider_cfg, system_prompt, user_text, **kw):
        return ("Query type: Dispatch\nRequires attention: yes\n"
                "Wait 10 minutes: no\nAlert now: yes\n"
                "Reasoning: urgent.\nLink: link")
    ai_client.chat = fake_chat

    async def run():
        class FakeClient:
            @staticmethod
            def permalink(cid, ts, domain=""):
                return f"https://x/archives/{cid}/p{ts.replace('.', '')}"

            async def auth_test(self):
                return {"url": "https://x"}

        # immediate fire in sound-only mode
        await p.process_message({"id": "C9", "name": "22933-test-driver"},
                               {"ts": "888.1", "text": "urgent help", "user": "u1"},
                               FakeClient)
        assert posts == [], "sound-only mode must never post to Slack"
        alerts = db.list_alerts()
        assert len(alerts) == 1, f"expected 1 alert, got {alerts}"
        assert alerts[0]["kind"] == "sound-only"
        assert db.unacked_count() == 1   # still counted for the alarm/loop

        # delayed fire in sound-only mode
        db.enqueue_delayed("888.2",
                           {"channel": {"id": "C9", "name": "22933-test-driver"},
                            "msg": {"ts": "888.2", "text": "still stuck"},
                            "link": "https://x/p8882"}, -5)

        async def not_resolved(payload, ts):
            return {"resolved": "no", "responded_by": "", "reasoning": "none"}
        p._verify_thread = not_resolved
        await p.check_delayed_queue()
        assert posts == [], "sound-only mode must never post to Slack"
        alerts = db.list_alerts()
        assert len(alerts) == 2, f"expected 2 alerts, got {alerts}"
        assert all(a["kind"] == "sound-only" for a in alerts)
        assert db.unacked_count() == 2
        con = db._conn()
        row = con.execute(
            "SELECT status FROM delayed_queue WHERE message_ts='888.2'").fetchone()
        con.close()
        assert row["status"] == "fired", row["status"]

        # toggle back ON -> posting resumes (no retry loop for the old item)
        await server.update_settings({"alert_post_enabled": True})
        db.enqueue_delayed("888.3",
                           {"channel": {"id": "C9", "name": "22933-test-driver"},
                            "msg": {"ts": "888.3", "text": "post me"},
                            "link": "https://x/p8883"}, -5)
        await p.check_delayed_queue()
        assert len(posts) == 1, f"posting must resume when ON, got {posts}"

    asyncio.run(run())
    print("alert post toggle (sound-only mode, default ON) OK")


def test_provider_toggles_and_fallback():
    """Per-provider Enabled toggles + opt-in auto-fallback."""
    from app import server
    from app.config import DEFAULT_PROVIDERS
    import app.pipeline as pl

    db.init_db()
    server._merge_default_providers()
    db.set_setting("active_provider", "strata")

    # defaults: every provider enabled, auto-fallback OFF
    s = asyncio.run(server.get_settings())
    assert all(v["enabled"] for v in s["providers"].values())
    assert s["provider_fallback"] is False

    # disabling the ACTIVE provider auto-switches to the next enabled one
    res = asyncio.run(server.update_settings(
        {"providers": {"strata": {"enabled": False}}}))
    assert res["ok"] is True
    s = asyncio.run(server.get_settings())
    assert s["providers"]["strata"]["enabled"] is False
    assert s["active_provider"] != "strata"
    assert s["providers"][s["active_provider"]]["enabled"] is True

    # a disabled provider cannot be made active
    res = asyncio.run(server.update_settings({"active_provider": "strata"}))
    assert getattr(res, "status_code", 200) == 400
    assert asyncio.run(server.get_settings())["active_provider"] != "strata"

    # re-enabling is allowed but does NOT steal the active slot back
    res = asyncio.run(server.update_settings(
        {"providers": {"strata": {"enabled": True}}}))
    assert res["ok"] is True
    s = asyncio.run(server.get_settings())
    assert s["providers"]["strata"]["enabled"] is True
    assert s["active_provider"] != "strata"

    # the LAST enabled provider cannot be disabled
    db.set_setting("active_provider", "claude")
    for name in ("lmstudio", "openjev", "deepseek", "kimi", "qwen"):
        r = asyncio.run(server.update_settings(
            {"providers": {name: {"enabled": False}}}))
        assert r["ok"] is True
    r = asyncio.run(server.update_settings(
        {"providers": {"strata": {"enabled": False}}}))
    assert r["ok"] is True  # claude is still enabled -> allowed
    r = asyncio.run(server.update_settings(
        {"providers": {"claude": {"enabled": False}}}))
    assert getattr(r, "status_code", 200) == 400
    s = asyncio.run(server.get_settings())
    assert s["providers"]["claude"]["enabled"] is True
    assert s["active_provider"] == "claude"

    # reset providers to defaults for the fallback sub-test
    db.set_setting("providers", {n: dict(c) for n, c in DEFAULT_PROVIDERS.items()})

    async def run():
        # --- opt-in auto-fallback in the pipeline ---
        db.set_setting("active_provider", "provA")
        db.set_setting("providers", {
            "provA": {"label": "A", "base_url": "http://a/v1", "model": "a",
                      "enabled": True},
            "provB": {"label": "B", "base_url": "http://b/v1", "model": "b",
                      "enabled": True},
            "provC": {"label": "C", "base_url": "http://c/v1", "model": "c",
                      "enabled": False},
        })
        p = Pipeline()

        # chain: active first, disabled excluded, settings order after
        assert [n for n, _ in p.enabled_provider_chain()] == ["provA", "provB"]

        calls: list = []
        real_chat = pl._ai_chat

        async def fake_chat(cfg, sp, ut, **kw):
            calls.append(cfg.get("_provider_name"))
            if cfg.get("_provider_name") == "provA":
                raise ai_client.AIError("A is down")
            return ("Query type: Test\nRequires attention: no\n"
                    "Wait 10 minutes: no\nAlert now: no\nReasoning: ok\n")

        pl._ai_chat = fake_chat
        try:
            # OFF: only the selected provider is tried — failure propagates
            db.set_setting("provider_fallback", False)
            calls.clear()
            try:
                await p._classify_with_fallback("hello")
                raise AssertionError("expected AIError with fallback OFF")
            except ai_client.AIError:
                pass
            assert calls == ["provA"]

            # ON: the next enabled provider takes over and succeeds
            db.set_setting("provider_fallback", True)
            calls.clear()
            cls = await p._classify_with_fallback("hello")
            assert calls == ["provA", "provB"]
            assert cls["query_type"] == "Test"
        finally:
            pl._ai_chat = real_chat
            # leave the test DB in the default state
            db.set_setting("providers",
                           {n: dict(c) for n, c in DEFAULT_PROVIDERS.items()})
            db.set_setting("active_provider", "strata")
            db.set_setting("provider_fallback", False)

    asyncio.run(run())
    print("provider toggles + opt-in auto-fallback OK")


def test_parse_suggestions():
    """Suggestion parser: lines, JSON array, fences, numbering, dedupe, caps."""
    from app.ai_client import parse_suggestions

    # one option per line
    assert parse_suggestions("I'm checking into this\nLet me look right now") == [
        "I'm checking into this", "Let me look right now"]
    # numbering / bullets / "Option 1:" prefixes stripped
    got = parse_suggestions("1. First one\n- second\nOption 3: third")
    assert got == ["First one", "second", "third"]
    # code-fenced JSON array
    got = parse_suggestions('```json\n["On it", "Checking now"]\n```')
    assert got == ["On it", "Checking now"]
    # dedupe (case-insensitive) and quote stripping
    got = parse_suggestions('"On it"\nOn it\non IT')
    assert got == ["On it"]
    # junk -> empty; long lines truncated to 300 chars; max 8 options
    assert parse_suggestions("") == []
    assert parse_suggestions("no usable output here!!\n\n   ") is not None
    assert len(parse_suggestions("\n".join(f"x{i}" for i in range(12)))) == 8
    assert len(parse_suggestions("y" * 500)[0]) == 300
    print("suggestion parser OK")


def test_suggest_and_send_reply():
    """Alerts-tab reply flow, fully mocked — nothing is ever posted for real."""
    from app import server
    import app.slack_writer as sw_mod
    import app.slack_client as sc_mod

    db.init_db()
    db.clear_alerts()
    db.set_setting("thinking", True)  # earlier tests may leave it OFF
    db.set_setting("thinking_effort", "medium")  # earlier tests may change it
    db.set_setting("slack_token", "xoxp-fake")
    db.set_setting("active_provider", "strata")
    db.set_setting("providers", {"strata": {"label": "Strata (local)",
                                            "base_url": "http://127.0.0.1:1/v1",
                                            "api_key": "", "model": "m"}})
    aid = db.create_alert("dry-run", "Urgent", "driver help",
                          channel_id="C9", channel_name="ch9",
                          message_ts="111.222")

    orig_chat = server.chat
    orig_writer = sw_mod.SlackWriter
    orig_client = sc_mod.SlackReadOnlyClient

    async def fake_chat(provider_cfg, system_prompt, user_text, **kw):
        # thread context path must not blow up with the fake client below
        captured_suggest["sp"] = system_prompt
        if kw.get("out") is not None:
            kw["out"]["thinking"] = "picking the warmest acknowledgement"
        return "On it now\nLet me check right away\nChecking into this"

    posted = []
    captured_suggest = {}

    class FakeWriter:
        def __init__(self, token, allow_write=False):
            assert allow_write is True, "manual send must use explicit approval"
            assert token == "xoxp-fake"

        async def post_thread_reply(self, channel, thread_ts, text):
            posted.append(("thread", channel, thread_ts, text))
            return {"ok": True, "ts": "222.333"}

        async def post_message(self, channel, text):
            posted.append(("channel", channel, "", text))
            return {"ok": True, "ts": "222.333"}

    class FakeClient:
        def __init__(self, token):
            pass

        async def replies(self, channel_id, ts, limit=200):
            return [{"ts": "111.222", "text": "original"},
                    {"ts": "111.223", "text": "someone looked at it"}]

    server.chat = fake_chat
    sw_mod.SlackWriter = FakeWriter
    sc_mod.SlackReadOnlyClient = FakeClient
    try:
        # --- suggest: AI-only, returns options, never posts ---
        res = asyncio.run(server.suggest_responses({"alert_id": aid}))
        assert res["ok"] is True
        assert res["suggestions"] == ["On it now", "Let me check right away",
                                      "Checking into this"]
        assert posted == [], "suggest-responses must never post"
        # thinking toggle is honored here too (directive + captured reasoning)
        assert "Think carefully step by step" in captured_suggest["sp"], \
            "suggest-reply must honor the thinking toggle"
        assert res.get("thinking") == "picking the warmest acknowledgement"

        # decision providers refused
        db.set_setting("providers", {"strata": {"label": "S", "kind": "decision",
                                               "base_url": "http://x/v1",
                                               "api_key": "", "model": "m"}})
        res = asyncio.run(server.suggest_responses({"alert_id": aid}))
        assert res.status_code == 400

        # unknown alert -> 404
        db.set_setting("providers", {"strata": {"label": "S", "base_url":
                                               "http://127.0.0.1:1/v1",
                                               "api_key": "", "model": "m"}})
        res = asyncio.run(server.suggest_responses({"alert_id": 999999}))
        assert res.status_code == 404

        # --- send: requires confirmed=true ---
        res = asyncio.run(server.send_reply({"alert_id": aid, "text": "On it now"}))
        assert res.status_code == 400  # no confirmation flag
        assert posted == []

        res = asyncio.run(server.send_reply({"alert_id": aid, "text": "  ",
                                             "confirmed": True}))
        assert res.status_code == 400  # empty text rejected

        res = asyncio.run(server.send_reply({"alert_id": aid, "text": "On it now",
                                             "confirmed": True}))
        assert res["ok"] is True
        assert posted == [("thread", "C9", "111.222", "On it now")], \
            f"expected one thread reply, got {posted}"

        # alert without message_ts falls back to a plain channel post
        aid2 = db.create_alert("dry-run", "No thread", "x",
                               channel_id="C9", channel_name="ch9")
        res = asyncio.run(server.send_reply({"alert_id": aid2, "text": "Ok",
                                             "confirmed": True}))
        assert res["ok"] is True
        assert posted[-1] == ("channel", "C9", "", "Ok")
        print("suggest + manual send (mocked) OK")
    finally:
        server.chat = orig_chat
        sw_mod.SlackWriter = orig_writer
        sc_mod.SlackReadOnlyClient = orig_client
        db.clear_alerts()


def test_post_with_fallback():
    """Posting token chain: DEFAULT is the user token only (no bot reliance);
    with the 'posting_bot_fallback' toggle ON, the bot token is a fallback
    when Slack refuses (e.g. missing_scope). Fully mocked — nothing is ever
    posted for real."""
    from app import db
    import app.slack_writer as sw_mod

    db.init_db()
    db.set_setting("slack_token", "xoxp-fake")
    db.set_setting("slack_bot_token", "xoxb-fake")

    orig_writer = sw_mod.SlackWriter
    tried = []

    # DEFAULT (toggle OFF): posts use the user token only — the bot token is
    # never touched even though one is stored.
    assert db.get_setting("posting_bot_fallback", False) is False, \
        "bot fallback must default to OFF"

    class DefaultOk:
        def __init__(self, token, allow_write=False):
            assert allow_write is True, "posting needs explicit approval"
            tried.append(token)

        async def post_thread_reply(self, channel, thread_ts, text):
            return {"ok": True, "ts": "1.1"}

    sw_mod.SlackWriter = DefaultOk
    _, label = asyncio.run(sw_mod.post_with_fallback("C1", "111.222", "hi"))
    assert tried == ["xoxp-fake"] and label == "user token", \
        f"default must post with user token only: {tried}"
    assert db.get_setting("posting_bot_fallback", False) is False

    # toggle ON: user token first, bot token as fallback on refusal
    db.set_setting("posting_bot_fallback", True)
    tried.clear()

    class RefuseUserWriter:
        def __init__(self, token, allow_write=False):
            assert allow_write is True, "fallback posting needs explicit approval"
            self.token = token

        async def post_thread_reply(self, channel, thread_ts, text):
            tried.append(self.token)
            if self.token == "xoxp-fake":
                raise RuntimeError("missing_scope")   # user token can't write
            return {"ok": True, "ts": "9.9"}

        async def post_message(self, channel, text):
            tried.append(self.token)
            if self.token == "xoxp-fake":
                raise RuntimeError("missing_scope")
            return {"ok": True, "ts": "9.9"}

    sw_mod.SlackWriter = RefuseUserWriter
    try:
        data, label = asyncio.run(
            sw_mod.post_with_fallback("C1", "111.222", "hello"))
        assert label == "bot token", label
        assert data["ts"] == "9.9"
        assert tried == ["xoxp-fake", "xoxb-fake"], \
            f"user token must be tried first, bot second: {tried}"

        # every token refuses -> last error propagates
        class RefuseAll(RefuseUserWriter):
            async def post_thread_reply(self, channel, thread_ts, text):
                tried.append(self.token)
                raise RuntimeError("missing_scope")

        sw_mod.SlackWriter = RefuseAll
        try:
            asyncio.run(sw_mod.post_with_fallback("C1", "111.222", "x"))
            raise AssertionError("expected the last error to propagate")
        except RuntimeError as e:
            assert "missing_scope" in str(e)

        # bot token identical to user token -> tried once, no duplicate post
        db.set_setting("slack_bot_token", "xoxp-fake")
        tried.clear()

        class OkWriter(RefuseUserWriter):
            async def post_thread_reply(self, channel, thread_ts, text):
                tried.append(self.token)
                return {"ok": True, "ts": "9.9"}

        sw_mod.SlackWriter = OkWriter
        _, label = asyncio.run(
            sw_mod.post_with_fallback("C1", "111.222", "hi"))
        assert tried == ["xoxp-fake"], f"duplicate token tried: {tried}"
        assert label == "user token"
        print("posting token chain (user default, opt-in bot fallback) OK")
    finally:
        sw_mod.SlackWriter = orig_writer


def test_thread_scan_catches_in_thread_driver_messages():
    """conversations.history returns TOP-LEVEL messages only, so driver
    messages posted as thread replies are invisible to poll_once. The thread
    scan must catch them: deduped by ts, dispatcher chatter ignored, thread
    roots skipped, stale threads skipped, toggle honoured."""
    db.init_db()
    db.set_setting("dry_run", True)
    db.set_setting("slack_token", "xoxb-fake")
    db.set_setting("active_provider", "strata")
    db.set_setting("providers", {"strata": {"label": "Strata (local)",
                                            "base_url": "http://127.0.0.1:1/v1",
                                            "api_key": "", "model": "m"}})

    async def fake_chat(provider_cfg, system_prompt, user_text, **kw):
        return ("Query type: Dispatch\nRequires attention: no\n"
                "Wait 10 minutes: no\nAlert now: no\n"
                "Reasoning: mock.\nLink: link")

    ai_client.chat = fake_chat

    import app.pipeline as pl
    real_cls = pl.SlackReadOnlyClient
    now = time.time()
    state = {"threads": {}, "hist": []}

    class FakeClient:
        async def history(self, cid, oldest=None, limit=50):
            return list(state["hist"])

        async def replies(self, cid, ts, limit=100):
            return list(state["threads"].get(ts, []))

        @staticmethod
        def permalink(cid, ts, domain=""):
            return "https://x/p"

        async def auth_test(self):
            return {"url": "https://x"}

    async def run():
        for c in db.list_channels():
            db.remove_channel(c["id"])
        pl.SlackReadOnlyClient = lambda token: FakeClient()
        try:
            p = Pipeline()
            assert p.thread_scan_enabled() is True, "thread scan must default ON"
            db.add_channel("C920", "920-john", driver="John")

            root_ts = f"{now:.6f}"
            state["hist"] = [
                # active thread with replies -> scanned
                {"ts": root_ts, "text": "[John] need help", "user": "bot",
                 "reply_count": 2, "latest_reply": f"{now - 5:.6f}"},
                # thread last active 48h ago -> stale, skipped
                {"ts": f"{now - 100:.6f}", "text": "old thread root",
                 "user": "dispatch", "reply_count": 1,
                 "latest_reply": f"{now - 48 * 3600:.6f}"},
            ]
            state["threads"][root_ts] = [
                {"ts": root_ts, "text": "[John] need help", "user": "bot"},
                {"ts": f"{now - 4:.6f}",
                 "text": "[John] anyone got a load out of here?", "user": "bot"},
                {"ts": f"{now - 3:.6f}", "text": "on it", "user": "dispatch"},
            ]

            n = await p.thread_scan_once()
            assert n == 1, f"expected 1 in-thread driver message, got {n}"
            decs = [d for d in db.recent_decisions() if d["channel_id"] == "C920"]
            assert len(decs) == 1
            assert decs[0]["text"] == "[John] anyone got a load out of here?"

            # dedup: a second scan must not reprocess the same reply
            n2 = await p.thread_scan_once()
            assert n2 == 0, f"expected dedup on re-scan, got {n2}"

            # toggle OFF -> nothing scanned, even with a brand-new reply
            db.set_setting("thread_scan_enabled", False)
            state["threads"][root_ts].append(
                {"ts": f"{now - 2:.6f}", "text": "[John] still waiting",
                 "user": "bot"})
            n3 = await p.thread_scan_once()
            assert n3 == 0, "disabled scan must not process anything"

            # toggle back ON -> the pending reply is picked up exactly once
            db.set_setting("thread_scan_enabled", True)
            n4 = await p.thread_scan_once()
            assert n4 == 1, f"expected the pending reply once re-enabled, got {n4}"
        finally:
            pl.SlackReadOnlyClient = real_cls

    asyncio.run(run())
    print("thread scan (in-thread driver messages) OK")


def test_thread_context_for_classification():
    """Every message is classified WITH its full Slack thread: the thread is
    fetched at first-pull time (ROOT ts for replies, own ts for a top-level
    message with replies), formatted oldest-first with the classified message
    marked, and included in the classification input. Messages without thread
    activity skip the fetch; a pre-fetched thread is reused (no extra call)."""
    db.init_db()
    db.set_setting("dry_run", True)
    db.set_setting("slack_token", "xoxb-fake")
    db.set_setting("active_provider", "strata")
    db.set_setting("providers", {"strata": {"label": "S",
                                            "base_url": "http://127.0.0.1:1/v1",
                                            "api_key": "", "model": "m"}})

    captured: dict = {}

    async def fake_chat(provider_cfg, system_prompt, user_text, **kw):
        captured["ut"] = user_text
        return ("Query type: Dispatch\nRequires attention: no\n"
                "Wait 10 minutes: no\nAlert now: no\n"
                "Reasoning: mock.\nLink: link")

    ai_client.chat = fake_chat

    calls = []

    class FakeClient:
        async def replies(self, cid, ts, limit=100):
            calls.append(ts)
            if ts == "900.100":
                return [
                    {"ts": "900.100", "text": "[Tom] load 5534 is stuck", "user": "bot"},
                    {"ts": "900.222", "text": "[Tom] broker needs bol", "user": "bot"},
                    {"ts": "900.230", "text": "on it, calling the broker", "user": "dispatch"},
                ]
            if ts == "900.300":
                return [
                    {"ts": "900.300", "text": "[Tom] still stuck", "user": "bot"},
                    {"ts": "900.305", "text": "any update?", "user": "dispatch"},
                ]
            return []

        @staticmethod
        def permalink(cid, ts, domain=""):
            return "https://x/p"

        async def auth_test(self):
            return {"url": "https://x"}

    async def run():
        channel = {"id": "C9", "name": "ch"}
        p = Pipeline()

        # 1. A thread REPLY: fetched by its ROOT ts, whole thread included
        msg = {"ts": "900.222", "text": "[Tom] broker needs bol",
               "user": "bot", "thread_ts": "900.100"}
        await p.process_message(channel, msg, FakeClient())
        ut = captured["ut"]
        assert calls[-1] == "900.100", f"must fetch by ROOT ts, got {calls[-1]}"
        assert "MESSAGE THREAD" in ut
        assert "load 5534 is stuck" in ut            # root included
        assert "calling the broker" in ut            # dispatcher reply included
        assert "<<< THE MESSAGE BEING CLASSIFIED" in ut

        # 2. Top-level WITH replies: fetched by its own ts
        calls.clear()
        msg2 = {"ts": "900.300", "text": "[Tom] still stuck", "user": "bot",
                "reply_count": 2}
        await p.process_message(channel, msg2, FakeClient())
        assert calls == ["900.300"]
        assert "MESSAGE THREAD" in captured["ut"]

        # 3. Top-level WITHOUT replies: no fetch, no block
        calls.clear()
        msg3 = {"ts": "900.400", "text": "[Tom] heads up", "user": "bot"}
        await p.process_message(channel, msg3, FakeClient())
        assert calls == [], "no thread activity -> no replies() call"
        assert "MESSAGE THREAD" not in captured["ut"]

        # 4. Pre-fetched thread (thread-scan path) -> reused, no extra call
        calls.clear()
        msg4 = {"ts": "900.500", "text": "[Tom] update", "user": "bot",
                "thread_ts": "900.100"}
        await p.process_message(channel, msg4, FakeClient(),
                                thread_msgs=[{"ts": "900.100", "text": "root"},
                                             {"ts": "900.500", "text": "[Tom] update"}])
        assert calls == [], "pre-fetched thread must not refetch"
        assert "MESSAGE THREAD" in captured["ut"]
        print("thread context at first pull OK")

    asyncio.run(run())


def test_verify_thread_uses_thread_root():
    """Regression (false delayed alerts): a thread REPLY's own ts must NOT be
    passed to conversations.replies — that returns only the reply itself and
    reads as an empty thread, firing false alerts. The re-check must query the
    thread ROOT so the AI sees the actual replies."""
    import app.pipeline as pipeline_mod

    db.init_db()
    db.set_setting("dry_run", True)
    db.set_setting("thinking", True)  # earlier tests may leave it OFF
    db.set_setting("thinking_effort", "medium")  # earlier tests may change it
    db.set_setting("slack_token", "xoxb-fake")
    db.set_setting("active_provider", "strata")
    db.set_setting("providers", {"strata": {"label": "S",
                                            "base_url": "http://127.0.0.1:1/v1",
                                            "api_key": "", "model": "m"}})

    asked = []
    captured = {}

    class FakeClient:
        async def replies(self, cid, ts, limit=100):
            asked.append(ts)
            # what Slack really returns for the ROOT ts: the whole thread
            return [
                {"ts": "900.100", "text": "[Tom] broker needs bol", "user": "bot"},
                {"ts": "900.222", "text": "[Tom] she can't get in touch", "user": "bot"},
                {"ts": "900.240", "text": "got the bol, all set", "user": "dispatch"},
            ]

    async def fake_chat(provider_cfg, system_prompt, user_text, **kw):
        captured["ut"] = user_text
        captured["sp"] = system_prompt
        # realistic: the model only emits reasoning when prompted to think
        if kw.get("out") is not None and "Think carefully" in system_prompt:
            kw["out"]["thinking"] = "weighing the thread replies"
        return "Resolved: yes\nResponded by: dispatch\nReasoning: bol sorted."

    orig_cls = pipeline_mod.SlackReadOnlyClient
    orig_chat = ai_client.chat
    pipeline_mod.SlackReadOnlyClient = lambda token: FakeClient()
    ai_client.chat = fake_chat
    try:
        p = Pipeline()
        payload = {"channel": {"id": "C9", "name": "ch"},
                   "msg": {"ts": "900.222", "text": "[Tom] she can't get in touch",
                           "user": "bot", "thread_ts": "900.100"}}
        # thinking toggle ON (default): directive appended, reasoning captured
        verdict = asyncio.run(p._verify_thread(payload, "900.222"))
        assert asked == ["900.100"], f"re-check must use ROOT ts: {asked}"
        assert verdict and verdict["resolved"] == "yes"
        # the AI sees the dispatcher's resolving reply, not an empty thread
        assert "all set" in captured["ut"]
        assert "(no other messages yet)" not in captured["ut"]
        assert "Think carefully step by step" in captured["sp"], \
            "re-check must honor the thinking toggle"
        assert verdict.get("thinking") == "weighing the thread replies"

        # effort level applies to the re-check directive too
        db.set_setting("thinking_effort", "high")
        asked.clear(); captured.clear()
        verdict = asyncio.run(p._verify_thread(payload, "900.222"))
        assert "exhaustively" in captured["sp"], captured["sp"]
        db.set_setting("thinking_effort", "medium")  # restore for later tests

        # thinking toggle OFF: no directive, no thinking captured
        db.set_setting("thinking", False)
        asked.clear(); captured.clear()
        verdict = asyncio.run(p._verify_thread(payload, "900.222"))
        assert verdict and verdict["resolved"] == "yes"
        assert "Think carefully" not in captured["sp"]
        assert not verdict.get("thinking")
        db.set_setting("thinking", True)
        print("verify-thread uses thread root (false-alert regression) OK")
        print("verify-thread thinking toggle OK")
    finally:
        pipeline_mod.SlackReadOnlyClient = orig_cls
        ai_client.chat = orig_chat


def test_reactions_in_ai_context():
    """Slack emoji reactions ride along free with conversations.history /
    conversations.replies and are fed into the AI context: the latest
    message's own reactions, every thread reply, recent channel messages,
    and the delayed re-check prompt (the highest-value spot — dispatchers
    ✅ a message once it is handled). Reactions are CONTEXT ONLY — there is
    no auto-cancel shortcut, the AI still decides. Messages without
    reactions render EXACTLY as before: no hint noise in any prompt."""
    import app.pipeline as pipeline_mod
    from app.pipeline import format_reactions, REACTIONS_HINT

    # --- 1. format_reactions formatting ---------------------------------
    assert format_reactions({"reactions": [{"name": "white_check_mark",
                                            "count": 2}]}) == "✅ ×2"
    assert format_reactions({"reactions": [{"name": "white_check_mark"}]}) == "✅"
    assert format_reactions({"reactions": [{"name": "eyes", "count": 1}]}) == "👀"
    # unknown names fall back to the Slack-style :name: form
    assert format_reactions({"reactions": [{"name": "weird_name",
                                            "count": 1}]}) == ":weird_name:"
    assert format_reactions({"reactions": []}) == ""
    assert format_reactions({}) == ""
    assert format_reactions({"reactions": None}) == ""
    # malformed entries are skipped without raising
    assert format_reactions({"reactions": [{}, "junk",
                                           {"name": "x", "count": "bad"}]}) == ""
    print("format_reactions OK")

    # --- 2/3. classification path (process_message) ----------------------
    db.init_db()
    db.set_setting("dry_run", True)
    db.set_setting("thinking", True)
    db.set_setting("thinking_effort", "medium")
    db.set_setting("slack_token", "xoxb-fake")
    db.set_setting("active_provider", "strata")
    db.set_setting("providers", {"strata": {"label": "S",
                                            "base_url": "http://127.0.0.1:1/v1",
                                            "api_key": "", "model": "m"}})

    captured: dict = {}
    with_rx = {"flag": True}

    async def fake_chat(provider_cfg, system_prompt, user_text, **kw):
        captured["ut"] = user_text
        if "Other messages in its thread" in user_text:   # verdict re-check
            return ("Resolved: yes\nResponded by: dispatch\n"
                    "Reasoning: dispatcher marked it handled.")
        return ("Query type: Dispatch\nRequires attention: no\n"
                "Wait 10 minutes: no\nAlert now: no\n"
                "Reasoning: mock.\nLink: link")

    class FakeClient:
        @staticmethod
        def permalink(cid, ts, domain=""):
            return "https://x/p"

        async def auth_test(self):
            return {"url": "https://x"}

        async def history(self, cid, limit=12):
            older = [{"ts": "899.100", "text": "old chatter", "user": "u9"}]
            if with_rx["flag"]:
                older.append({"ts": "899.200", "text": "watching this",
                              "user": "u8",
                              "reactions": [{"name": "warning", "count": 1}]})
            return older

        async def replies(self, cid, ts, limit=100):
            root = {"ts": "900.100", "text": "[Tom] load 5534 is stuck",
                    "user": "bot"}
            reply = {"ts": "900.222", "text": "[Tom] broker needs bol",
                     "user": "bot"}
            if with_rx["flag"]:
                root["reactions"] = [{"name": "white_check_mark", "count": 1}]
                reply["reactions"] = [{"name": "eyes", "count": 2}]
            return [root, reply]

    orig_chat = ai_client.chat
    orig_cls = pipeline_mod.SlackReadOnlyClient
    ai_client.chat = fake_chat

    try:
        async def run():
            channel = {"id": "C9", "name": "ch"}
            p = Pipeline()

            # with reactions: latest msg + thread + recent context surfaced
            with_rx["flag"] = True
            msg = {"ts": "900.222", "text": "[Tom] broker needs bol",
                   "user": "bot", "thread_ts": "900.100",
                   "reactions": [{"name": "white_check_mark", "count": 2}]}
            await p.process_message(channel, msg, FakeClient())
            ut = captured["ut"]
            assert "Reactions on this message: ✅ ×2" in ut
            assert REACTIONS_HINT in ut
            assert "[reactions: 👀 ×2]" in ut      # thread reply reaction
            assert "[reactions: ⚠️]" in ut         # recent-context reaction

            # without reactions: EXACTLY the old shape — no noise anywhere
            with_rx["flag"] = False
            msg2 = {"ts": "900.300", "text": "[Tom] still stuck",
                    "user": "bot", "thread_ts": "900.100"}
            await p.process_message(channel, msg2, FakeClient())
            ut2 = captured["ut"]
            assert "[reactions:" not in ut2
            assert "Emoji reactions" not in ut2
            assert "Reactions on" not in ut2
            assert "MESSAGE THREAD" in ut2         # context still intact
        asyncio.run(run())
        print("reactions in classification context OK")

        # --- 4. delayed re-check (_verify_thread) ------------------------
        pipeline_mod.SlackReadOnlyClient = lambda token: FakeClient()
        p = Pipeline()
        payload = {"channel": {"id": "C9", "name": "ch"},
                   "msg": {"ts": "900.100", "text": "[Tom] load 5534 is stuck",
                           "user": "bot"}}

        # dispatcher ✅ on the parent + 👀 on a reply: both visible to the AI
        with_rx["flag"] = True
        captured.clear()
        verdict = asyncio.run(p._verify_thread(payload, "900.100"))
        assert verdict and verdict["resolved"] == "yes"
        ut = captured["ut"]
        assert "Reactions on the original message: ✅" in ut
        assert "[reactions: 👀 ×2]" in ut
        assert REACTIONS_HINT in ut

        # no reactions: prompt shape unchanged (hint not prepended, no lines)
        with_rx["flag"] = False
        captured.clear()
        verdict2 = asyncio.run(p._verify_thread(payload, "900.100"))
        assert verdict2 and verdict2["resolved"] == "yes"
        ut2 = captured["ut"]
        assert ut2.startswith("Original message (posted")
        assert "[reactions:" not in ut2
        assert "Emoji reactions" not in ut2
        assert "Reactions on the original message" not in ut2
        assert "Other messages in its thread (1)" in ut2
        print("reactions in delayed re-check context OK")
    finally:
        ai_client.chat = orig_chat
        pipeline_mod.SlackReadOnlyClient = orig_cls


def test_feed_persistence_survives_restart():
    """Feed events + bubbles are persisted to SQLite and reloaded, so an app
    restart replays the same history instead of a blank feed."""
    from app.activity import ActivityFeed, feed

    db.init_db()

    async def run():
        await feed.clear_persisted()
        await feed.publish("settings", "Thinking ON (medium effort)")
        await feed.update_bubble("C700:700.001", created=700.001,
                                text="[Sam] eta?", channel_name="700-sam",
                                sender="U700", status="queued",
                                queued={"fire_at": 700.001 + 600,
                                        "delay_minutes": 10})
        await feed.update_bubble("C700:700.001", status="rechecked",
                                outcome="resolved by dispatch")

        # simulate an app restart: fresh feed instance, same DB
        f2 = ActivityFeed()
        assert any(e["message"] == "Thinking ON (medium effort)"
                   for e in f2._history), f2._history
        snaps = f2.bubbles_snapshot()
        assert len(snaps) == 1, snaps
        b = snaps[0]
        assert b["key"] == "C700:700.001"
        assert b["status"] == "rechecked"          # latest state persisted
        assert b["outcome"] == "resolved by dispatch"
        assert b["queued"]["fire_at"] == 700.001 + 600

    asyncio.run(run())

    async def cleanup():
        await feed.clear_persisted()

    asyncio.run(cleanup())
    print("feed persistence (events + bubbles survive restart) OK")


def test_queued_bubbles_seeded_on_startup():
    """Pending delayed queue items get their feed bubble recreated at startup,
    so the wait + countdown is visible again right after a restart."""
    from app.activity import feed

    db.init_db()

    async def run():
        await feed.clear_persisted()
        # use the value enqueue actually stored — computing it separately
        # races the clock (coarse Windows time resolution made this flaky)
        fire_at = db.enqueue_delayed("800.001", {
            "channel": {"id": "C800", "name": "800-kyle"},
            "msg": {"ts": "800.001", "text": "[Kyle] home time?",
                    "user": "U800"},
            "link": "https://x/p800001", "delay_minutes": 10,
        }, 600)
        p = Pipeline()
        await p.restore_queued_bubbles()
        snaps = feed.bubbles_snapshot()
        assert len(snaps) == 1, snaps
        b = snaps[0]
        assert b["key"] == "C800:800.001"
        assert b["status"] == "queued"
        assert b["queued"]["fire_at"] == fire_at
        assert b["queued"]["delay_minutes"] == 10
        assert b["text"] == "[Kyle] home time?"
        assert b["channel_name"] == "800-kyle"

    asyncio.run(run())

    async def cleanup():
        await feed.clear_persisted()
        con = db._conn()
        con.execute("DELETE FROM delayed_queue")
        con.commit()
        con.close()

    asyncio.run(cleanup())
    print("queued bubble seeding on startup OK")


def test_log_action_finalizes_bubble():
    """LIVE mode: a message classified as 'no action needed' (route 'log')
    must finalize the bubble as Done and record a 'log' decision. This path
    used to fall through silently, leaving the bubble stuck at 'classifying'
    forever and nothing in the decisions tab."""
    from app.activity import feed

    db.init_db()
    orig_chat = ai_client.chat
    try:
        db.set_setting("dry_run", False)
        db.set_setting("slack_token", "xoxb-fake")
        db.set_setting("active_provider", "strata")
        db.set_setting("providers", {"strata": {"label": "Strata (local)",
                                                "base_url": "http://127.0.0.1:1/v1",
                                                "api_key": "", "model": "m"}})

        async def fake_chat(provider_cfg, system_prompt, user_text, **kw):
            return ("Query type: Dispatch\nRequires attention: no\n"
                    "Wait 10 minutes: no\nAlert now: no\n"
                    "Reasoning: routine update.\nLink: link")
        ai_client.chat = fake_chat
        p = Pipeline()

        class FakeClient:
            async def history(self, cid, oldest=None, limit=50):
                return []

            @staticmethod
            def permalink(cid, ts, domain=""):
                return f"https://x/archives/{cid}/p{ts.replace('.', '')}"

            async def auth_test(self):
                return {"url": "https://x"}

        async def run():
            await feed.clear_persisted()
            await p.process_message({"id": "C901", "name": "901-test"},
                                    {"ts": "901.001", "text": "[Sam] ok",
                                     "user": "u1"}, FakeClient())
            bub = next((b for b in feed.bubbles_snapshot()
                        if b["key"] == "C901:901.001"), None)
            assert bub, feed.bubbles_snapshot()
            assert bub.get("status") == "done", bub.get("status")
            assert "no action needed" in bub.get("outcome", ""), bub.get("outcome")
            decs = [d for d in db.recent_decisions() if d["ts"] == "901.001"]
            assert decs and decs[0]["action"] == "log", decs

        asyncio.run(run())
        print("log action finalizes bubble (live mode) OK")
    finally:
        ai_client.chat = orig_chat
        db.set_setting("dry_run", True)
        asyncio.run(feed.clear_persisted())


def test_stuck_bubbles_recovered_on_startup():
    """Startup recovery: persisted bubbles still at 'classifying' (the app was
    killed mid-processing, or an old build never finalized 'log' messages) get
    finalized — Done when the classification result exists, Failed when it
    doesn't. Finalized or queued bubbles are never touched."""
    from app.activity import feed

    db.init_db()

    async def run():
        await feed.clear_persisted()
        # classified, but the outcome was never written (the old 'log' gap)
        await feed.update_bubble("C900:900.001", created=900.001,
                                 text="[Sam] ok", channel_name="900-sam",
                                 sender="U900", status="classifying",
                                 result={"query_type": "Dispatch"})
        # killed mid-classification: no result yet
        await feed.update_bubble("C900:900.002", created=900.002,
                                 text="[Sam] eta?", channel_name="900-sam",
                                 sender="U900", status="classifying")
        # already finalized / waiting: must not be touched
        await feed.update_bubble("C900:900.003", created=900.003,
                                 text="[Sam] done", channel_name="900-sam",
                                 sender="U900", status="done",
                                 outcome="logged — no action needed (Dispatch)")
        await feed.update_bubble("C900:900.004", created=900.004,
                                 text="[Sam] waiting", channel_name="900-sam",
                                 sender="U900", status="queued",
                                 queued={"fire_at": 900.004 + 600,
                                         "delay_minutes": 10})

        p = Pipeline()
        await p.recover_stuck_bubbles()

        snaps = {b["key"]: b for b in feed.bubbles_snapshot()}
        assert len(snaps) == 4, snaps
        b1 = snaps["C900:900.001"]
        assert b1["status"] == "done", b1["status"]
        assert "no action needed" in b1.get("outcome", ""), b1.get("outcome")
        assert "Dispatch" in b1.get("outcome", ""), b1.get("outcome")
        b2 = snaps["C900:900.002"]
        assert b2["status"] == "failed", b2["status"]
        assert "restart" in b2.get("error", ""), b2.get("error")
        assert snaps["C900:900.003"]["status"] == "done"
        assert snaps["C900:900.003"]["outcome"] == \
            "logged — no action needed (Dispatch)"
        assert snaps["C900:900.004"]["status"] == "queued"

    asyncio.run(run())

    async def cleanup():
        await feed.clear_persisted()

    asyncio.run(cleanup())
    print("stuck bubble recovery on startup OK")


_SECRET_PATTERNS = [
    r"xox[baprs]-[A-Za-z0-9-]{10,}",          # Slack tokens (real-shaped only)
    r"sk-ant-[A-Za-z0-9_-]{20,}",             # Anthropic API key
    r"sk-[A-Za-z0-9_-]{20,}",                 # OpenAI-style key
    r"ghp_[A-Za-z0-9]{20,}",                  # GitHub classic PAT
    r"github_pat_[A-Za-z0-9_]{20,}",          # GitHub fine-grained PAT
    r"AIza[0-9A-Za-z_-]{20,}",                # Google API key
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----",    # PEM private key
]
_SECRET_SKIP_DIRS = {".git", "__pycache__", "build", "dist", "extracted", "tools"}
_SECRET_EXTS = {".py", ".js", ".html", ".bat", ".md", ".txt", ".json", ".yml", ".yaml", ".ps1", ".spec"}


def test_no_secrets_in_tracked_files():
    """Permanent guard: no real-shaped credential may appear in any file that
    would be committed. Fake test tokens (xoxb-fake etc.) don't match because
    real Slack tokens are 40+ chars; UI placeholders and docs prose don't
    either. Skips dev-only folders that are gitignored anyway."""
    import re

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    patterns = [re.compile(p) for p in _SECRET_PATTERNS]
    offenders = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in _SECRET_SKIP_DIRS]
        for name in filenames:
            if os.path.splitext(name)[1].lower() not in _SECRET_EXTS:
                continue
            path = os.path.join(dirpath, name)
            try:
                with open(path, "r", encoding="utf-8", errors="ignore") as fh:
                    text = fh.read()
            except OSError:
                continue
            for pat in patterns:
                m = pat.search(text)
                if m:
                    offenders.append(f"{os.path.relpath(path, root)}: {pat.pattern} -> {m.group(0)[:12]}...")
    assert not offenders, "Secret-shaped strings found (never commit credentials):\n" + "\n".join(offenders)
    print("no secrets in tracked files OK")


def test_thread_prompt_afterhours_rules_and_migration():
    """Re-check prompt rules: ANY non-driver response cancels the delayed alert
    (thread replies AND newer top-level channel messages — people often answer
    outside the thread), EXCEPT afterhours department holding statements
    ("not working right now, they'll fix it when they come") which the AI must
    recognise and name in its reasoning — those still fire. Installs still on
    the previous defaults get the new ones at startup; user edits are never
    overwritten."""
    from app import prompt as P
    from app.server import _migrate_thread_prompt

    tp = P.DEFAULT_THREAD_PROMPT
    assert "deferral" in tp.lower()           # deferrals count (relaxed rule)
    assert "[driver name]" in tp.lower()      # driver messages never count
    assert "newer top-level" in tp.lower()    # newer channel messages scanned too
    dec = P.DEFAULT_THREAD_DECISIONS["resolved"]["instructions"].lower()
    assert "afterhours" in dec, "decision-model path must match the rules"
    assert "newer top-level" in dec, "decision-model path must know about newer messages"

    db.init_db()
    db.set_setting("thread_prompt", P.LEGACY_THREAD_PROMPT)
    _migrate_thread_prompt()
    assert db.get_setting("thread_prompt") == P.DEFAULT_THREAD_PROMPT
    # idempotent
    _migrate_thread_prompt()
    assert db.get_setting("thread_prompt") == P.DEFAULT_THREAD_PROMPT
    # user edits are NEVER overwritten
    db.set_setting("thread_prompt", "my own re-check rules")
    _migrate_thread_prompt()
    assert db.get_setting("thread_prompt") == "my own re-check rules"
    # installs still on the previous thread-only generation also migrate,
    # for both the chat prompt and the decision-model questions
    db.set_setting("thread_prompt", P.PREV_THREAD_PROMPT)
    db.set_setting("thread_decisions", P.PREV_THREAD_DECISIONS)
    _migrate_thread_prompt()
    assert db.get_setting("thread_prompt") == P.DEFAULT_THREAD_PROMPT
    assert db.get_setting("thread_decisions") == P.DEFAULT_THREAD_DECISIONS
    print("afterhours prompt rules + migration OK")


def test_cash_advance_prompt_rules_and_migration():
    """Cash-advance rule: ANY driver asking for a cash advance / paycheck
    advance is ALWAYS an immediate alert, whether or not a manager is tagged
    or mentioned. Installs still on the previous (lumper-fee generation)
    defaults get the new ones at startup; user edits are never overwritten."""
    from app import prompt as P
    from app.server import _migrate_classification_prompts

    assert "cash advance" in P.DEFAULT_SYSTEM_PROMPT.lower()
    dq = P.DEFAULT_DECISION_QUESTIONS
    assert "cash advance" in dq["alert_now"]["instructions"].lower()
    assert "cash advance request" in dq["wait_10_minutes"]["instructions"].lower()

    db.init_db()
    db.set_setting("system_prompt", P.LUMPER_SYSTEM_PROMPT)
    db.set_setting("decision_questions", P.LUMPER_DECISION_QUESTIONS)
    _migrate_classification_prompts()
    assert db.get_setting("system_prompt") == P.DEFAULT_SYSTEM_PROMPT
    assert db.get_setting("decision_questions") == P.DEFAULT_DECISION_QUESTIONS
    # idempotent
    _migrate_classification_prompts()
    assert db.get_setting("system_prompt") == P.DEFAULT_SYSTEM_PROMPT
    # user edits are NEVER overwritten
    db.set_setting("system_prompt", "my own classification rules")
    _migrate_classification_prompts()
    assert db.get_setting("system_prompt") == "my own classification rules"
    print("cash-advance prompt rules + migration OK")


def test_polling_pause():
    """The Pause polling toggle idles all three background loops (channel
    scans, thread-reply scans, queued re-checks) while checked; unchecking
    resumes them without a restart, and message cursors are untouched."""

    async def run():
        db.init_db()
        p = Pipeline()
        p._pause_wake = 0.05  # don't wait the real 15 s idle wake in tests
        calls = {"poll": 0, "thread": 0, "queue": 0}

        async def poll_once():
            calls["poll"] += 1
            return 0

        async def thread_scan_once():
            calls["thread"] += 1
            return 0

        async def check_delayed_queue():
            calls["queue"] += 1

        p.poll_once = poll_once
        p.thread_scan_once = thread_scan_once
        p.check_delayed_queue = check_delayed_queue

        # --- paused from the start: every loop idles, nothing is called ---
        db.set_setting("polling_paused", True)
        assert p.polling_paused() is True
        p.start()
        await asyncio.sleep(0.3)
        assert calls == {"poll": 0, "thread": 0, "queue": 0}, \
            f"paused loops must not touch Slack: {calls}"

        # --- uncheck mid-run: all three resume without a restart ---
        db.set_setting("polling_paused", False)
        await asyncio.sleep(0.3)
        assert calls["poll"] >= 1 and calls["thread"] >= 1 and calls["queue"] >= 1, \
            f"resume must restart every loop: {calls}"
        await p.stop()

        # --- paused again on a fresh instance: setting persists, still idle ---
        db.set_setting("polling_paused", True)
        p2 = Pipeline()
        p2._pause_wake = 0.05
        p2.poll_once = poll_once
        p2.thread_scan_once = thread_scan_once
        p2.check_delayed_queue = check_delayed_queue
        before = dict(calls)
        p2.start()
        await asyncio.sleep(0.3)
        assert calls == before, f"paused instance must stay idle: {calls}"
        await p2.stop()

        db.set_setting("polling_paused", False)
        print("polling pause OK")

    asyncio.run(run())


if __name__ == "__main__":
    test_parse_classification()
    test_parse_thread_verdict()
    test_route_action()
    test_db_roundtrip()
    test_driver_message_filter()
    test_pipeline_process_message_mocked()
    test_delayed_queue_fires_and_cancels()
    test_delayed_post_retry_cap()
    test_timing_settings()
    test_cloud_providers_registered()
    test_decision_classification_and_routing()
    test_decision_verdict()
    test_decisions_client_validation_and_concurrency()
    test_pipeline_decision_mode_mocked()
    test_no_write_methods_exist()
    test_writer_requires_explicit_approval()
    test_session_fallback()
    test_alert_crud_and_prune()
    test_pipeline_persists_alerts()
    test_driver_name_extraction_and_auto_add()
    test_thinking_context_and_prompts()
    test_bubble_lifecycle()
    test_default_sound()
    test_alert_sound_loop_setting()
    test_alert_post_toggle()
    test_provider_toggles_and_fallback()
    test_parse_suggestions()
    test_suggest_and_send_reply()
    test_post_with_fallback()
    test_thread_scan_catches_in_thread_driver_messages()
    test_thread_context_for_classification()
    test_verify_thread_uses_thread_root()
    test_reactions_in_ai_context()
    test_feed_persistence_survives_restart()
    test_queued_bubbles_seeded_on_startup()
    test_log_action_finalizes_bubble()
    test_stuck_bubbles_recovered_on_startup()
    test_no_secrets_in_tracked_files()
    test_thread_prompt_afterhours_rules_and_migration()
    test_cash_advance_prompt_rules_and_migration()
    test_polling_pause()
    print("\nALL TESTS PASSED")