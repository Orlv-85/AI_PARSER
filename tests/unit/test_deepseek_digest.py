import ast
import importlib.util
import json
import re
import shutil
import subprocess
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml
from fixture_options import options  # pylint: disable=import-error


def _load_bridge_module():
    script = Path(__file__).resolve().parents[2] / "scripts" / "digest_generator.py"
    spec = importlib.util.spec_from_file_location("deepseek_digest_bridge", script)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_generator_supports_server_host_python() -> None:
    source = Path("scripts/digest_generator.py").read_text(encoding="utf-8")
    ast.parse(source, feature_version=(3, 10))


def test_generator_exposes_only_current_provider_and_prompt() -> None:
    generator = _load_bridge_module()
    parser = generator.__dict__["_build_parser"]()
    assert "publish-antigravity-digest" not in parser.format_help()
    args = parser.parse_args(
        [
            "publish-deepseek-digest",
            "--base-url",
            "http://example.test",
            "--report-date",
            "2026-10-03",
        ]
    )
    assert Path(args.prompt).is_file()
    assert Path(args.prompt).name == "digest_prompt.txt"


def test_compose_contains_only_application_services() -> None:
    config = yaml.safe_load(Path("docker-compose.prod.yml").read_text(encoding="utf-8"))
    assert set(config["services"]) == {"app", "db", "caddy"}


def test_deepseek_retries_network_timeout(monkeypatch) -> None:
    generator = _load_bridge_module()
    items = [{"url": "https://example.com/story", "summary": "A concrete finding."}]
    responses = iter(
        [
            RuntimeError("Network timeout for https://api.deepseek.com/chat/completions"),
            _completion(items),
        ]
    )

    def read(*_args, **_kwargs):
        response = next(responses)
        if isinstance(response, Exception):
            raise response
        return response

    monkeypatch.setattr(generator, "read_json_response", read)
    result = generator.run_deepseek_chunk(
        api_key="test-only-key",
        model="deepseek-flash",
        prompt="Return JSON.",
        report_date="2026-10-03",
        articles=[{"url": items[0]["url"], "title": "Finding"}],
    )
    assert result == {items[0]["url"]: items[0]["summary"]}


@pytest.mark.parametrize("field", ["summary", "content"])
def test_fallback_uses_clean_article_text(field) -> None:
    bridge = _load_bridge_module()
    payload = bridge.build_feed_digest_payload(
        items=[
            {
                "title": "A new release",
                "url": "https://example.com/story",
                "summary": "No summary available.",
                field: (
                    "<style>secret CSS</style><script>alert(1)</script><template>hidden</template>"
                    "<p>The release adds <b>retrieval</b> with reranking &amp; citations.</p>"
                    "<p>The post A new release appeared first on Example.</p>"
                ),
            }
        ],
        report_date="2026-10-03",
    )
    summary = payload["groups"][0]["items"][0]["summary"]
    assert summary == "The release adds retrieval with reranking & citations."
    assert "Source:" not in summary


def test_fallback_bounds_long_excerpt_and_ignores_placeholder_summary() -> None:
    bridge = _load_bridge_module()
    excerpt = bridge.__dict__["_source_excerpt"](
        {
            "summary": "Source: Example. Included in the daily digest.",
            "content": "A concrete result. " + "Another useful result " * 50,
        }
    )
    assert excerpt == "A concrete result."
    assert len(excerpt) <= 400
    excerpt = bridge.__dict__["_source_excerpt"]({"content": "specific detail " * 100})
    assert len(excerpt) <= 400
    assert excerpt.endswith("...")


def _completion(items):
    return {
        "choices": [
            {
                "finish_reason": "stop",
                "message": {
                    "content": json.dumps(
                        {
                            "report_date": "2026-10-03",
                            "items": items,
                        }
                    )
                },
            }
        ]
    }


def test_deepseek_sends_text_and_verifies_complete_coverage(monkeypatch) -> None:
    bridge = _load_bridge_module()
    captured = []
    result_items = [{"url": "https://example.com/story", "summary": "Release adds citations."}]

    def read(url, **kwargs):
        captured.append((url, kwargs))
        return _completion(result_items)

    monkeypatch.setattr(bridge, "read_json_response", read)
    result = bridge.run_deepseek_chunk(
        api_key="test-only-key",
        model="deepseek-flash",
        prompt="Return JSON summaries.",
        report_date="2026-10-03",
        articles=[
            {
                "url": "https://example.com/story",
                "title": "Release",
                "summary": "<p>A stored summary.</p>",
                "content": "<p>Full article details.</p>",
            }
        ],
    )
    assert result == {"https://example.com/story": "Release adds citations."}
    assert captured[0][0] == "https://api.deepseek.com/chat/completions"
    request = json.loads(captured[0][1]["body"])
    assert request["response_format"] == {"type": "json_object"}
    assert request["thinking"] == {"type": "disabled"}
    row = json.loads(request["messages"][1]["content"])["articles"][0]
    assert row["content"] == "Full article details."
    assert row["summary"] == "A stored summary."
    assert captured[0][1]["headers"] == {"Authorization": "Bearer test-only-key"}


@pytest.mark.parametrize(
    "bad_items",
    [
        [],
        [{"url": "https://example.com/other", "summary": "Wrong URL."}],
        [
            {
                "url": "https://example.com/story",
                "summary": "Source: X. Included in the daily digest.",
            }
        ],
        [{"url": "https://example.com/story", "summary": "x" * 401}],
        [{"url": "https://example.com/story", "summary": "Duplicate."}] * 2,
    ],
)
def test_deepseek_rejects_bad_response_without_publishing(monkeypatch, bad_items) -> None:
    bridge = _load_bridge_module()
    calls = []

    def read(url, **_kwargs):
        calls.append(url)
        if "/api/news/links" in url:
            assert "include_content=true" in url
            return [{"url": "https://example.com/story", "title": "Release", "content": "Details"}]
        assert url == "https://api.deepseek.com/chat/completions"
        return _completion(bad_items)

    monkeypatch.setattr(bridge, "read_json_response", read)
    with pytest.raises(RuntimeError, match="invalid summaries"):
        bridge.publish_deepseek_digest(
            base_url="http://example.test",
            report_date="2026-10-03",
            limit=200,
            api_key="test-only-key",
            model="deepseek-flash",
            prompt_path=Path("automation/digest_prompt.txt"),
        )
    assert len(calls) == 3
    assert not any("/api/news/digests" in url for url in calls)


def test_deepseek_request_errors_do_not_expose_key(monkeypatch) -> None:
    bridge = _load_bridge_module()

    def read(*_args, **_kwargs):
        raise RuntimeError("HTTP 401: test-only-key invalid")

    monkeypatch.setattr(bridge, "read_json_response", read)
    with pytest.raises(RuntimeError) as error:
        bridge.run_deepseek_chunk(
            api_key="test-only-key",
            model="deepseek-flash",
            prompt="Return JSON.",
            report_date="2026-10-03",
            articles=[],
        )
    assert "test-only-key" not in str(error.value)
    assert "[redacted]" in str(error.value)


def test_deepseek_publishes_all_chunks_and_verifies_saved_digest(monkeypatch) -> None:
    bridge = _load_bridge_module()
    saved = {}
    items = [
        {
            "title": "Release details",
            "url": f"https://example.com/{index}",
            "content": f"Release {index} adds citations.",
        }
        for index in range(2)
    ]
    ai_calls = []

    def read(url, **kwargs):
        if "/api/news/links" in url:
            return items
        if url == "https://api.deepseek.com/chat/completions":
            rows = json.loads(json.loads(kwargs["body"])["messages"][1]["content"])["articles"]
            ai_calls.append(rows)
            return _completion([{"url": row["url"], "summary": row["content"]} for row in rows])
        if "body" in kwargs:
            saved.update(json.loads(kwargs["body"]))
        return dict(saved)

    monkeypatch.setattr(bridge, "read_json_response", read)
    result = bridge.publish_deepseek_digest(
        base_url="http://example.test",
        report_date="2026-10-03",
        limit=200,
        api_key="test-only-key",
        model="deepseek-flash",
        chunk_size=1,
        prompt_path=Path("automation/digest_prompt.txt"),
    )
    assert result["mode"] == "deepseek"
    assert result["chunk_count"] == 2
    assert result["fetched_count"] == result["saved_count"] == 2
    assert len(ai_calls) == 2
    summaries = [row["summary"] for group in saved["groups"] for row in group["items"]]
    assert summaries == ["Release 0 adds citations.", "Release 1 adds citations."]


@pytest.mark.parametrize(
    "bad_response",
    [
        {"choices": []},
        {"choices": [{"finish_reason": "length", "message": {"content": "{}"}}]},
        {"choices": [{"finish_reason": "stop", "message": {"content": "not JSON"}}]},
    ],
)
def test_deepseek_retries_invalid_output(monkeypatch, bad_response) -> None:
    bridge = _load_bridge_module()
    good = [{"url": "https://example.com/story", "summary": "A concrete finding."}]
    responses = iter([bad_response, _completion(good)])
    monkeypatch.setattr(bridge, "read_json_response", lambda *_args, **_kwargs: next(responses))
    result = bridge.run_deepseek_chunk(
        api_key="test-only-key",
        model="deepseek-flash",
        prompt="Return JSON.",
        report_date="2026-10-03",
        articles=[{"url": good[0]["url"], "title": "Finding"}],
    )
    assert result == {good[0]["url"]: good[0]["summary"]}


def test_missing_key_fails_before_fetch_or_publish(monkeypatch) -> None:
    bridge = _load_bridge_module()
    monkeypatch.setattr(
        bridge, "read_json_response", lambda *_args, **_kwargs: pytest.fail("network")
    )
    with pytest.raises(RuntimeError, match="DS_API_KEY"):
        bridge.publish_deepseek_digest(
            base_url="http://example.test",
            report_date="2026-10-03",
            limit=200,
            api_key="",
            model="deepseek-flash",
            prompt_path=Path("unused"),
        )


def _daily_job(tmp_path, **opts):  # pylint: disable=too-many-locals
    """Run the job script with fake docker/flock/timeout and only the tools it needs on PATH."""
    publish_exit, signals_exit, with_timeout, env, args, from_scripts_dir = options(
        opts,
        publish_exit=0,
        signals_exit=0,
        with_timeout=True,
        env=None,
        args=("2026-10-03",),
        from_scripts_dir=False,
    )
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    script = scripts / "run_daily_digest_job.sh"
    script.write_text(
        Path("scripts/run_daily_digest_job.sh").read_text(encoding="utf-8"), encoding="utf-8"
    )
    (tmp_path / ".env").write_text('DS_API_KEY="test-only-key"\n', encoding="utf-8")
    (tmp_path / ".last_deploy_image").write_text("release:tested\n", encoding="utf-8")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for tool in ("sh", "date", "cat", "dirname", "basename", "grep"):
        (bin_dir / tool).symlink_to(shutil.which(tool))
    fakes = {
        "docker": ('printf "docker %s|image=%s\\n" "$*" "$APP_IMAGE" >> "$TEST_LOG"\n'
                   'case "$*" in *"daily-publish --catch-up"*) '
                   'for report in "$HOME"/data/daily-enrichment/*/report.json; do '
                   '[ -f "$report" ] || continue; '
                   'printf \'{ "state": "published" }\\n\' > "$report"; done; '
                   'exit "$PUBLISH_EXIT";; '
                   '*daily-publish*) exit "$PUBLISH_EXIT";; '
                   '*daily-signals*) exit "$SIGNALS_EXIT";; '
                   '*period-signals*) exit "${PERIOD_EXIT:-0}";; esac\nexit 0\n'),
        "flock": 'printf "flock %s\\n" "$*" >> "$TEST_LOG"\nshift 3\nexec "$@"\n',
    }
    if with_timeout:
        fakes["timeout"] = 'printf "timeout %s\\n" "$*" >> "$TEST_LOG"\nshift 3\nexec "$@"\n'
    for name, body in fakes.items():
        (bin_dir / name).write_text("#!/bin/sh\n" + body, encoding="utf-8")
        (bin_dir / name).chmod(0o755)
    values = {
        "PATH": str(bin_dir), "HOME": str(tmp_path),
        "TEST_LOG": str(tmp_path / "calls"),
        "PUBLISH_EXIT": str(publish_exit), "SIGNALS_EXIT": str(signals_exit),
        "DS_API_KEY": "",
        **(env or {}),
    }
    command = ["sh", "./run_daily_digest_job.sh"] if from_scripts_dir else ["sh", str(script)]
    result = subprocess.run(
        [*command, *args], env=values, capture_output=True, text=True, check=False,
        cwd=scripts if from_scripts_dir else tmp_path,
    )
    log = tmp_path / "calls"
    calls = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
    return result, calls


@pytest.mark.parametrize("fallback", ["0", "1"])
def test_daily_job_publishes_then_runs_signals_under_one_lock(tmp_path, fallback) -> None:
    result, calls = _daily_job(tmp_path, env={"AINEWS_DIGEST_ALLOW_FALLBACK": fallback})
    assert result.returncode == 0, result.stderr
    flocks = [c for c in calls if c.startswith("flock ")]
    assert len(flocks) == 1 and "-w 7200 /tmp/ai-news-auto-update.lock" in flocks[0]
    docker = [c for c in calls if c.startswith("docker ")]
    assert len(docker) == 3
    assert "ai-news daily-publish --report-date 2026-10-03" in docker[0]
    assert all(c.endswith("image=release:tested") for c in docker)
    assert "--name ai-news-signals-2026-10-03 app ai-news daily-signals" in docker[1]
    assert "--report-date 2026-10-03 --max-seconds 2520" in docker[1]
    # 017: the period step comes last, under the same lock, with its own bounded timeout
    assert "--name ai-news-period-signals app ai-news period-signals" in docker[2]
    assert [c for c in calls if c.startswith("timeout ")] == [
        "timeout -k 30 2700 docker compose -f docker-compose.prod.yml run --rm --name "
        "ai-news-signals-2026-10-03 app ai-news daily-signals --report-date 2026-10-03 "
        "--max-seconds 2520",
        "timeout -k 30 600 docker compose -f docker-compose.prod.yml run --rm --name "
        "ai-news-period-signals app ai-news period-signals"]
    assert "antigravity" not in " ".join(calls)
    assert "test-only-key" not in " ".join(calls) + result.stdout + result.stderr


def test_daily_job_publish_failure_skips_signals(tmp_path) -> None:
    result, calls = _daily_job(tmp_path, publish_exit=1)
    assert result.returncode == 1
    docker = [c for c in calls if c.startswith("docker ")]
    assert len(docker) == 1 and "daily-publish" in docker[0]


def test_digest_job_held_skips_signals_and_exits_zero(tmp_path) -> None:
    result, calls = _daily_job(tmp_path, publish_exit=2)
    assert result.returncode == 0
    assert "daily-publish held: collection paused" in result.stderr
    assert len([call for call in calls if call.startswith("docker ")]) == 1


def test_digest_job_catch_up_runs_signals_for_each_published_day(tmp_path) -> None:
    today = datetime.now(UTC).date()
    first = today - timedelta(days=3)
    second = today - timedelta(days=2)
    yesterday = today - timedelta(days=1)
    reports = tmp_path / "data" / "daily-enrichment"
    for day in (first, second):
        path = reports / day.isoformat() / "report.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('{ "state": "held_collection_paused" }\n', encoding="utf-8")
    yesterday_report = reports / yesterday.isoformat() / "report.json"
    yesterday_report.parent.mkdir(parents=True, exist_ok=True)
    yesterday_report.write_text('{ "state": "published" }\n', encoding="utf-8")

    result, calls = _daily_job(tmp_path, args=("--catch-up",))

    assert result.returncode == 0, result.stderr
    docker = [call for call in calls if call.startswith("docker ")]
    assert "ai-news daily-publish --catch-up" in docker[0]
    signals = [call for call in docker if "daily-signals" in call]
    assert len(signals) == 2
    assert f"--report-date {first.isoformat()}" in signals[0]
    assert f"--report-date {second.isoformat()}" in signals[1]


def test_daily_job_signals_failure_keeps_success_and_removes_container(tmp_path) -> None:
    result, calls = _daily_job(tmp_path, signals_exit=124)
    assert result.returncode == 0
    assert "daily-signals failed or timed out" in result.stderr
    # F17: the cleanup is bounded too.
    removal = [c for c in calls if "docker rm -f" in c]
    assert removal[0] == "timeout -k 10 60 docker rm -f ai-news-signals-2026-10-03"
    assert removal[1].startswith("docker rm -f ai-news-signals-2026-10-03")


def test_daily_job_period_signals_failure_keeps_success_and_removes_container(tmp_path) -> None:
    result, calls = _daily_job(tmp_path, env={"PERIOD_EXIT": "124"})
    assert result.returncode == 0
    assert "period-signals failed or timed out" in result.stderr
    assert calls[-2] == "timeout -k 10 60 docker rm -f ai-news-period-signals"
    assert calls[-1].startswith("docker rm -f ai-news-period-signals")


def test_daily_job_skips_signals_when_budget_is_spent(tmp_path) -> None:
    started = str(int(time.time()) - 14000)
    result, calls = _daily_job(tmp_path, args=("--locked", "2026-10-03", started))
    assert result.returncode == 0
    assert "daily-signals skipped" in result.stderr
    assert [c for c in calls if c.startswith("flock ")] == []
    docker = [c for c in calls if c.startswith("docker ")]
    assert len(docker) == 1 and "--report-date 2026-10-03" in docker[0]


def test_daily_job_without_timeout_binary_skips_signals(tmp_path) -> None:
    # F17: without `timeout` the signals step would have no hard bound; skip it, exit 0.
    result, calls = _daily_job(tmp_path, with_timeout=False)
    assert result.returncode == 0, result.stderr
    assert "daily-signals skipped: timeout is not installed" in result.stderr
    docker = [c for c in calls if c.startswith("docker ")]
    assert len(docker) == 1 and "daily-publish" in docker[0]


def test_daily_job_locked_entry_without_start_or_date_falls_back(tmp_path) -> None:
    result, calls = _daily_job(tmp_path, args=("--locked",))
    assert result.returncode == 0, result.stderr
    yesterday = (datetime.now(UTC).date() - timedelta(days=1)).isoformat()
    assert f"daily-publish --report-date {yesterday}" in calls[0]


def test_daily_job_ignores_inherited_lock_marker(tmp_path) -> None:
    # N2: a lock marker in the environment does not skip the host lock.
    result, calls = _daily_job(tmp_path, env={
        "AINEWS_DAILY_JOB_LOCKED": "1", "REPORT_DATE": "2026-01-01",
        "AINEWS_DAILY_JOB_START": "1"})
    assert result.returncode == 0, result.stderr
    assert len([c for c in calls if c.startswith("flock ")]) == 1
    assert "daily-publish --report-date 2026-10-03" in calls[1]
    assert any("--max-seconds 2520" in c for c in calls)


def test_daily_job_started_by_relative_path(tmp_path) -> None:
    result, calls = _daily_job(tmp_path, from_scripts_dir=True)
    assert result.returncode == 0, result.stderr
    assert len([c for c in calls if c.startswith("docker ")]) == 3


def _fetch_job(tmp_path, *, fetch_exit=0, held_report=False, digest_exit=0):
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    for name in ("run_daily_fetch_job.sh", "run_daily_digest_job.sh"):
        (scripts / name).write_text(
            Path("scripts", name).read_text(encoding="utf-8"), encoding="utf-8")
    (tmp_path / ".last_deploy_image").write_text("release:tested\n", encoding="utf-8")
    yesterday = (datetime.now(UTC).date() - timedelta(days=1)).isoformat()
    if held_report:
        report = tmp_path / "data" / "daily-enrichment" / yesterday / "report.json"
        report.parent.mkdir(parents=True, exist_ok=True)
        report.write_text('{ "state": "held_collection_paused" }\n', encoding="utf-8")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for tool in ("sh", "date", "cat", "dirname", "basename", "grep"):
        (bin_dir / tool).symlink_to(shutil.which(tool))
    fakes = {
        "flock": 'printf "flock %s\\n" "$*" >> "$TEST_LOG"\nshift 3\nexec "$@"\n',
        "docker": ('printf "docker %s\\n" "$*" >> "$TEST_LOG"\n'
                   'case "$*" in *"ai-news fetch --once"*) exit "$FETCH_EXIT";; '
                   '*"daily-publish --catch-up"*) '
                   'for report in "$HOME"/data/daily-enrichment/*/report.json; do '
                   '[ -f "$report" ] || continue; '
                   'printf \'{ "state": "published" }\\n\' > "$report"; done; '
                   'exit "$PUBLISH_EXIT";; esac\nexit 0\n'),
    }
    for name, body in fakes.items():
        (bin_dir / name).write_text("#!/bin/sh\n" + body, encoding="utf-8")
        (bin_dir / name).chmod(0o755)
    log = tmp_path / "calls"
    env = {"PATH": str(bin_dir), "HOME": str(tmp_path), "TEST_LOG": str(log),
           "FETCH_EXIT": str(fetch_exit), "PUBLISH_EXIT": str(digest_exit), "APP_IMAGE": "",
           "COMPOSE_FILE": "docker-compose.prod.yml"}
    result = subprocess.run(
        ["sh", str(scripts / "run_daily_fetch_job.sh")], env=env, cwd=tmp_path,
        capture_output=True, text=True, check=False)
    return result, log.read_text(encoding="utf-8").splitlines() if log.exists() else []


@pytest.mark.parametrize("fetch_exit,held_report,catch_up", [
    (0, True, True), (0, False, False), (17, True, False),
])
def test_fetch_job_runs_catch_up_only_after_success_with_recent_hold(
    tmp_path, fetch_exit, held_report, catch_up,
):
    result, calls = _fetch_job(tmp_path, fetch_exit=fetch_exit, held_report=held_report)

    assert result.returncode == fetch_exit
    assert any("ai-news fetch --once" in call for call in calls if call.startswith("docker "))
    catch_up_calls = [call for call in calls if "daily-publish --catch-up" in call]
    assert bool(catch_up_calls) is catch_up


def test_fetch_job_preserves_success_status_when_catch_up_fails(tmp_path):
    result, calls = _fetch_job(
        tmp_path, fetch_exit=0, held_report=True, digest_exit=23)

    assert result.returncode == 0
    assert any("daily-publish --catch-up" in call for call in calls)


def _archive_job(tmp_path, *, lock_exit=0, capture_exit=0):
    scripts = tmp_path / "scripts"
    scripts.mkdir(parents=True)
    (scripts / "run_daily_archive_job.sh").write_text(
        Path("scripts/run_daily_archive_job.sh").read_text(encoding="utf-8"), encoding="utf-8")
    (tmp_path / ".last_deploy_image").write_text("release:tested\n", encoding="utf-8")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for tool in ("sh", "cat", "dirname", "basename"):
        (bin_dir / tool).symlink_to(shutil.which(tool))
    fakes = {
        "flock": ('printf "flock %s\\n" "$*" >> "$TEST_LOG"\n'
                  '[ "$LOCK_EXIT" -eq 0 ] || exit "$LOCK_EXIT"\nshift 3\nexec "$@"\n'),
        "timeout": 'printf "timeout %s\\n" "$*" >> "$TEST_LOG"\nshift 3\nexec "$@"\n',
        "docker": ('printf "docker %s|image=%s\\n" "$*" "$APP_IMAGE" >> "$TEST_LOG"\n'
                   'case "$*" in *"archive capture"*)'
                   ' echo summary-stdout; exit "$CAPTURE_EXIT";; esac\nexit 0\n'),
    }
    for name, body in fakes.items():
        (bin_dir / name).write_text("#!/bin/sh\n" + body, encoding="utf-8")
        (bin_dir / name).chmod(0o755)
    log = tmp_path / "calls"
    env = {"PATH": str(bin_dir), "HOME": str(tmp_path), "TEST_LOG": str(log), "APP_IMAGE": "",
           "LOCK_EXIT": str(lock_exit), "CAPTURE_EXIT": str(capture_exit)}
    result = subprocess.run(["sh", str(scripts / "run_daily_archive_job.sh")], env=env,
                            cwd=tmp_path, capture_output=True, text=True, check=False)
    return result, log.read_text(encoding="utf-8").splitlines() if log.exists() else []


def test_archive_job_script_is_isolated(tmp_path):
    result, calls = _archive_job(tmp_path / "ok")
    assert (result.returncode, result.stderr) == (0, "")
    assert result.stdout == ""
    assert calls[0].startswith("flock -w 1800 /tmp/ai-news-auto-update.lock sh ")
    assert calls[0].endswith("/scripts/run_daily_archive_job.sh --locked")
    capture = ("docker compose -f docker-compose.prod.yml run --rm --name ai-news-archive app "
               "ai-news archive capture --max-seconds 1500|image=release:tested")
    assert calls[-2:] == ["timeout -k 30 1680 " + capture.split("|", maxsplit=1)[0], capture]
    assert calls[1:3] == ["timeout -k 10 60 docker rm -f ai-news-archive",
                          "docker rm -f ai-news-archive|image=release:tested"]

    result, calls = _archive_job(tmp_path / "timeout", capture_exit=124)
    assert result.returncode == 0
    assert result.stdout == ""
    assert result.stderr.splitlines() == [
        "archive capture failed or timed out (exit 124); other jobs are unaffected"]
    assert calls[-2:] == ["timeout -k 10 60 docker rm -f ai-news-archive",
                          "docker rm -f ai-news-archive|image=release:tested"]

    result, calls = _archive_job(tmp_path / "locked", lock_exit=1)
    assert result.returncode == 0
    assert result.stderr.splitlines() == [
        "archive capture skipped: host lock not acquired within 1800 s"]
    assert [call for call in calls if call.startswith("docker")] == []

    text = Path("scripts/run_daily_archive_job.sh").read_text(encoding="utf-8")
    assert "run_daily_fetch_job" not in text and "run_daily_digest_job" not in text


WORLD_LIMITS = {"collect": 2400, "screen": 2700, "texts": 900, "screen-b": 900}


def _world_job(tmp_path, **opts):  # pylint: disable=too-many-locals
    """Run the world job with fake flock, timeout and docker; `fail` is {"world texts": 124}."""
    enabled, env_file, lock_exit, fail, jev_key, job = options(
        opts, enabled="true", env_file=None, lock_exit=0, fail=None, jev_key="k", job="world")
    scripts = tmp_path / "scripts"
    scripts.mkdir(parents=True)
    script_name = f"run_daily_{job}_job.sh"
    (scripts / script_name).write_text(
        Path(f"scripts/{script_name}").read_text(encoding="utf-8"), encoding="utf-8")
    (tmp_path / ".last_deploy_image").write_text("release:tested\n", encoding="utf-8")
    if env_file is not None:
        (tmp_path / ".env").write_text(env_file, encoding="utf-8")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for tool in ("sh", "cat", "dirname", "basename", "date"):
        (bin_dir / tool).symlink_to(shutil.which(tool))
    fail = fail or {}
    fakes = {
        "flock": ('printf "flock %s\\n" "$*" >> "$TEST_LOG"\n'
                  '[ "$LOCK_EXIT" -eq 0 ] || exit "$LOCK_EXIT"\nshift 3\nexec "$@"\n'),
        "timeout": 'printf "timeout %s\\n" "$*" >> "$TEST_LOG"\nshift 3\nexec "$@"\n',
        "docker": ('printf "docker %s|image=%s\\n" "$*" "$APP_IMAGE" >> "$TEST_LOG"\n'
                   'case "$*" in *"world collect"*) echo collect-stdout;;'
                   ' *"world screen"*) echo screen-stdout;; *"world texts"*) echo texts-stdout;;'
                   ' *"bulletin daily"*) echo daily-stdout;;'
                   ' esac\n'
                   + "".join(f'case "$*" in *"{step}"*) exit {code};; esac\n'
                             for step, code in fail.items()) + "exit 0\n"),
    }
    for name, body in fakes.items():
        (bin_dir / name).write_text("#!/bin/sh\n" + body, encoding="utf-8")
        (bin_dir / name).chmod(0o755)
    log = tmp_path / "calls"
    env = {"PATH": str(bin_dir), "HOME": str(tmp_path), "TEST_LOG": str(log), "APP_IMAGE": "",
           "LOCK_EXIT": str(lock_exit)}
    if enabled is not None:
        switch = "AINEWS_WORLD_COLLECT_ENABLED" if job == "world" else "AINEWS_BULLETIN_JOB_ENABLED"
        env[switch] = enabled
    if jev_key is not None:
        env["JEV_API_KEY"] = jev_key
    result = subprocess.run(["sh", str(scripts / script_name)], env=env,
                            cwd=tmp_path, capture_output=True, text=True, check=False)
    return result, log.read_text(encoding="utf-8").splitlines() if log.exists() else []


def _world_runs(calls):
    """The `docker compose run` calls of a job, as the command after `ai-news `."""
    return [call.split("|", maxsplit=1)[0].split(" ai-news ", maxsplit=1)[1]
            for call in calls if call.startswith("docker compose")]


@pytest.mark.parametrize("enabled", [None, "false", "0", ""])
def test_bulletin_job_off_by_default(tmp_path, enabled):
    result, calls = _world_job(tmp_path, job="bulletin", enabled=enabled)
    assert result.returncode == 0 and result.stdout == "" and calls == []
    assert "AINEWS_BULLETIN_JOB_ENABLED is off" in result.stderr


def test_bulletin_job_runs_daily(tmp_path):
    result, calls = _world_job(tmp_path, job="bulletin")
    assert result.returncode == 0 and result.stderr == ""
    assert result.stdout == "daily-stdout\n"
    assert calls[0].startswith("flock -w 8100 /tmp/ai-news-auto-update.lock sh ")
    assert calls[0].endswith("/scripts/run_daily_bulletin_job.sh --locked")
    assert _world_runs(calls) == ["bulletin daily"]
    assert "timeout -k 30 1800 docker compose" in "\n".join(calls)
    assert all(call.endswith("|image=release:tested") for call in calls if "|image=" in call)
    assert sum(call.startswith("docker rm -f ai-news-bulletin") for call in calls) == 1


@pytest.mark.parametrize("lock_exit,fail", [(1, {}), (0, {"bulletin daily": 124})])
def test_bulletin_job_failure_is_isolated(tmp_path, lock_exit, fail):
    result, calls = _world_job(tmp_path, job="bulletin", lock_exit=lock_exit, fail=fail)
    assert result.returncode == 0
    if lock_exit:
        assert _world_runs(calls) == [] and "host lock not acquired within 8100 s" in result.stderr
    else:
        assert _world_runs(calls) == ["bulletin daily"]
        assert "failed or timed out (exit 124)" in result.stderr
        assert sum(call.startswith("docker rm -f ai-news-bulletin") for call in calls) == 2


def test_bulletin_job_env_file(tmp_path):
    result, calls = _world_job(tmp_path, job="bulletin", enabled=None,
                              env_file='export AINEWS_BULLETIN_JOB_ENABLED="true" # on\r\n')
    assert result.returncode == 0 and _world_runs(calls) == ["bulletin daily"]


def test_world_job_script_runs_the_steps_in_order(tmp_path):
    result, calls = _world_job(tmp_path / "ok")
    day = (datetime.now(UTC) - timedelta(days=1)).date().isoformat()
    assert (result.returncode, result.stderr) == (0, "")
    assert result.stdout.splitlines() == ["screen-stdout", "texts-stdout", "screen-stdout"]
    assert calls[0].startswith("flock -w 1800 /tmp/ai-news-auto-update.lock sh ")
    assert calls[0].endswith("/scripts/run_daily_world_job.sh --locked")
    assert _world_runs(calls) == [
        "world collect", f"world screen --date {day}", f"world texts --date {day}",
        f"world screen --date {day}"]
    timeouts = [call for call in calls if call.startswith("timeout -k 30 ")]
    assert [call.split()[3] for call in timeouts] == [
        str(WORLD_LIMITS[step]) for step in ("collect", "screen", "texts", "screen-b")]
    assert all(call.endswith("|image=release:tested") for call in calls if "|image=" in call)
    assert not any("--max-usd" in call for call in calls)
    # a container removal before each step, and none of them is a step
    assert calls[1:3] == ["timeout -k 10 60 docker rm -f ai-news-world",
                          "docker rm -f ai-news-world|image=release:tested"]
    assert sum(call.startswith("docker rm -f") for call in calls) == 4


@pytest.mark.parametrize("step,code", [
    ("world collect", 124), ("world screen", 1), ("world texts", 137)])
def test_world_job_script_failed_step_does_not_stop_the_next(tmp_path, step, code):
    result, calls = _world_job(tmp_path / "fail", fail={step: code})
    day = (datetime.now(UTC) - timedelta(days=1)).date().isoformat()
    assert result.returncode == 0
    assert len(_world_runs(calls)) == 4  # all four steps were tried
    assert result.stderr.count("failed or timed out") == (2 if step == "world screen" else 1)
    name = "screen" if step == "world screen" else step.split()[1]
    assert f"world {name} failed or timed out (exit {code}); other jobs are unaffected" in (
        result.stderr)
    assert _world_runs(calls)[-1] == f"world screen --date {day}"
    assert sum(call.startswith("docker rm -f") for call in calls) == (
        6 if step == "world screen" else 5)  # one before each step, one after each failure


def test_world_job_script_skips_jev_without_key(tmp_path):
    day = (datetime.now(UTC) - timedelta(days=1)).date().isoformat()
    result, calls = _world_job(tmp_path / "nokey", jev_key=None)
    assert result.returncode == 0
    assert _world_runs(calls) == ["world collect", f"world texts --date {day}"]
    assert result.stderr.splitlines() == [
        "world screen skipped: JEV_API_KEY is not set",
        "world screen-b skipped: JEV_API_KEY is not set"]
    result, calls = _world_job(tmp_path / "envfile", jev_key=None,
                               env_file='JEV_API_KEY="from-env-file"  # key\n')
    assert result.stderr == ""
    assert len(_world_runs(calls)) == 4
    result, calls = _world_job(tmp_path / "empty", jev_key="", env_file="JEV_API_KEY=\n")
    assert len(_world_runs(calls)) == 2


def test_world_job_step_limits_fit_the_unit_timeout():
    text = Path("scripts/run_daily_world_job.sh").read_text(encoding="utf-8")
    limits = {name: int(value) for name, value in re.findall(r"^([A-Z_]+_LIMIT)=(\d+)", text, re.M)}
    assert limits == {"COLLECT_LIMIT": 2400, "SCREEN_LIMIT": 2700, "TEXTS_LIMIT": 900,
                      "ASSESS_LIMIT": 900}
    wait = int(re.search(r"^LOCK_WAIT=(\d+)", text, re.M).group(1))
    installer = Path("scripts/install_daily_timers.sh").read_text(encoding="utf-8")
    unit = int(re.search(r"daily-world.service.*?TimeoutStartSec=(\d+)", installer, re.S).group(1))
    kill_grace, removal = 30, 60
    worst = wait + sum(limits.values()) + len(limits) * (kill_grace + removal)
    assert worst < unit


def test_world_job_script_is_isolated(tmp_path):
    result, calls = _world_job(tmp_path / "locked", lock_exit=1)
    assert result.returncode == 0
    assert result.stdout == ""
    assert result.stderr.splitlines() == [
        "world collect skipped: host lock not acquired within 1800 s"]
    assert [call for call in calls if call.startswith("docker")] == []

    text = Path("scripts/run_daily_world_job.sh").read_text(encoding="utf-8")
    for other in ("fetch", "digest", "archive"):
        assert f"run_daily_{other}_job" not in text
    assert "NAME=ai-news-world" in text


@pytest.mark.parametrize("enabled,env_file", [
    (None, None), ("false", None), ("", "AINEWS_WORLD_COLLECT_ENABLED=false\n"),
    (None, "OTHER=1\n"),
])
def test_world_job_script_switch_off_does_nothing(tmp_path, enabled, env_file):
    result, calls = _world_job(tmp_path, enabled=enabled, env_file=env_file)
    assert result.returncode == 0
    assert result.stderr.splitlines() == [
        "world collect skipped: AINEWS_WORLD_COLLECT_ENABLED is off"]
    assert calls == []


@pytest.mark.parametrize("env_file,on", [
    ("AINEWS_WORLD_COLLECT_ENABLED=true\n", True),
    ("AINEWS_WORLD_COLLECT_ENABLED=TRUE\n", True),
    ("AINEWS_WORLD_COLLECT_ENABLED=Yes\n", True),
    ("AINEWS_WORLD_COLLECT_ENABLED=1\n", True),
    ("AINEWS_WORLD_COLLECT_ENABLED=on\n", True),
    ('AINEWS_WORLD_COLLECT_ENABLED="true"\n', True),
    ("AINEWS_WORLD_COLLECT_ENABLED='true'\n", True),
    ("AINEWS_WORLD_COLLECT_ENABLED=true\r\nOTHER=1\r\n", True),
    ("AINEWS_WORLD_COLLECT_ENABLED=true   \n", True),
    ("AINEWS_WORLD_COLLECT_ENABLED=true # nightly world\n", True),
    ("export AINEWS_WORLD_COLLECT_ENABLED=true\n", True),
    ("AINEWS_WORLD_COLLECT_ENABLED=false\nAINEWS_WORLD_COLLECT_ENABLED=true\n", True),
    ("AINEWS_WORLD_COLLECT_ENABLED=true\nAINEWS_WORLD_COLLECT_ENABLED=false\n", False),
    ("AINEWS_WORLD_COLLECT_ENABLED=\n", False),
    ("AINEWS_WORLD_COLLECT_ENABLED = true\n", False),
    ("AINEWS_WORLD_COLLECT_ENABLED=truely\n", False),
    ("# AINEWS_WORLD_COLLECT_ENABLED=true\n", False),
    ("AINEWS_WORLD_COLLECT_ENABLED=true # x\nAINEWS_WORLD_COLLECT_ENABLED=0\n", False),
])
def test_world_job_script_env_file_forms(tmp_path, env_file, on):
    result, calls = _world_job(tmp_path, enabled=None, env_file=env_file)
    assert result.returncode == 0
    assert any("ai-news world collect" in call for call in calls) is on


def test_world_job_script_switch_on_from_env_file(tmp_path):
    result, calls = _world_job(tmp_path, enabled=None,
                               env_file="X=1\nAINEWS_WORLD_COLLECT_ENABLED=true\n")
    assert result.returncode == 0
    assert any("ai-news world collect" in call for call in calls)


def test_nightly_health_days_follow_the_schedule():
    # GitHub starts scheduled runs hours late; a run at 01:38 must not check a digest due at 02:00.
    workflow = yaml.safe_load(
        Path(".github/workflows/nightly-health.yml").read_text(encoding="utf-8"))
    job = next(iter(workflow["jobs"].values()))
    commands = "\n".join(step.get("run", "") for step in job.get("steps", []))
    assert "today=\"$(date -u -d '3 hours ago' +%F)\"" in commands
    assert "yesterday=\"$(date -u -d '27 hours ago' +%F)\"" in commands
    assert "date -u +%F" not in commands and "-d yesterday" not in commands


def test_nightly_health_workflow_is_read_only():
    workflow = yaml.safe_load(
        Path(".github/workflows/nightly-health.yml").read_text(encoding="utf-8"))
    triggers = workflow.get("on", workflow.get(True))
    assert triggers["schedule"][0]["cron"] == "0 3 * * *"
    assert workflow["permissions"] == {"contents": "read"}
    assert len(workflow["jobs"]) == 1
    job = next(iter(workflow["jobs"].values()))
    assert job["timeout-minutes"] == 10
    commands = "\n".join(step.get("run", "") for step in job.get("steps", []))
    assert "read_collection_status" in commands
    assert "fetch_run_finished" in commands
    assert "MIN_DIGEST_SCOPE=5" in commands and "scope_count" in commands
    assert "yesterday_signals_within_limits" in commands
    assert re.search(r"\bsystemctl\b|\bdocker\s+compose\s+run\b|\brm\b|\brestart\b",
                     commands, flags=re.IGNORECASE) is None


@pytest.mark.parametrize(("report", "expected"), [
    ({"state": "ok", "brief": {"days": {"2026-10-29": "ok"}}}, "ok"),
    ({"state": "ok", "brief": None}, "ok"),
    ({"state": "cap_reached", "brief": None}, "failed"),
    ({"state": "deadline_reached", "brief": {"days": {}}}, "failed"),
    ({"state": "ok", "brief": {"days": {"2026-10-29": "skipped:brief_budget_exhausted"}}},
     "failed"),
    (None, "failed"),
])
def test_nightly_health_flags_signals_stopped_by_a_limit(report, expected):
    workflow = yaml.safe_load(
        Path(".github/workflows/nightly-health.yml").read_text(encoding="utf-8"))
    job = next(iter(workflow["jobs"].values()))
    commands = "\n".join(step.get("run", "") for step in job.get("steps", []))
    check = commands.split("signals_status=", 1)[1]
    code = check.split("python3 -c '", 1)[1].split("\n'", 1)[0]
    line = "" if report is None else json.dumps(report, sort_keys=True)
    result = subprocess.run(["python3", "-c", code], input=line, capture_output=True, text=True,
                            env={"REPORT_DATE": "2026-10-29"}, check=True)
    assert result.stdout.strip() == expected
