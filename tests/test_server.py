# CodingDude — a personal coding agent.
# Copyright (C) 2025 Cyberflex (https://www.cyberflex.io)
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.
"""HTTP seam: real server + worker subprocess, token auth, SSE, cancellation."""

import json
import socket
import threading
import time
from pathlib import Path

import httpx
import pytest
import uvicorn

from codingdude.events import TERMINAL_EVENTS
from codingdude.server import create_app


@pytest.fixture
def server(tmp_path, monkeypatch):
    monkeypatch.setenv('CODEDUDE_HOME', str(tmp_path / 'home'))
    # Isolation, not decoration: an earlier test's config can mirror a
    # provider key into the process environment (apply_provider_keys), which
    # is enough to make the configured fallback CONSTRUCTIBLE here. An armed
    # chain then answers for every scripted test model in this file - which is
    # how three #305 timeout tests started failing only in a full run.
    for key in ('ZAI_API_KEY', 'DEEPSEEK_API_KEY'):
        monkeypatch.delenv(key, raising=False)
    app = create_app(home=tmp_path / 'home', token='test-token')
    sock = socket.socket()
    sock.bind(('127.0.0.1', 0))
    port = sock.getsockname()[1]
    sock.close()
    config = uvicorn.Config(app, host='127.0.0.1', port=port, log_level='error')
    uvicorn_server = uvicorn.Server(config)
    thread = threading.Thread(target=uvicorn_server.run, daemon=True)
    thread.start()
    app.state.port = port
    for _ in range(50):
        try:
            httpx.get(f'http://127.0.0.1:{port}/health', timeout=1)
            break
        except Exception:
            time.sleep(0.1)
    yield app, f'http://127.0.0.1:{port}'
    uvicorn_server.should_exit = True
    thread.join(timeout=5)


def auth(version='o'):
    return {'Authorization': 'Bearer test-token'}


def create_session(base, workdir: Path) -> str:
    workdir.mkdir(parents=True, exist_ok=True)  # server rejects nonexistent dirs now
    r = httpx.post(
        f'{base}/sessions', json={'workdir': str(workdir)}, headers=auth(), timeout=10
    )
    assert r.status_code == 200, r.text
    return r.json()['session_id']


def collect_sse(base, run_id, timeout=30) -> list[dict]:
    events = []
    with httpx.stream(
        'GET', f'{base}/runs/{run_id}/events', headers=auth(), timeout=timeout
    ) as r:
        for line in r.iter_lines():
            if line.startswith('data: '):
                event = json.loads(line.removeprefix('data: '))
                events.append(event)
                if event.get('type') in TERMINAL_EVENTS:
                    return events
    return events


def test_health_and_auth_rejected(server):
    app, base = server
    assert httpx.get(f'{base}/health', timeout=5).status_code == 200
    # no token
    assert httpx.get(f'{base}/sessions?workdir=/', timeout=5).status_code == 401
    # wrong token
    r = httpx.get(
        f'{base}/sessions?workdir=/', headers={'Authorization': 'Bearer nope'}, timeout=5
    )
    assert r.status_code == 401


def test_session_create_list_resume(server, tmp_path):
    app, base = server
    workdir = tmp_path / 'proj'
    workdir.mkdir()
    session_id = create_session(base, workdir)

    listed = httpx.get(
        f'{base}/sessions', params={'workdir': str(workdir)}, headers=auth(), timeout=10
    ).json()
    assert session_id in [s['session_id'] for s in listed]
    assert httpx.get(
        f'{base}/sessions/{session_id}/messages', headers=auth(), timeout=10
    ).status_code == 200


def test_run_streams_ag_ui_events(server, tmp_path):
    app, base = server
    workdir = tmp_path / 'proj2'
    workdir.mkdir()
    session_id = create_session(base, workdir)

    r = httpx.post(
        f'{base}/sessions/{session_id}/runs',
        json={'prompt': 'say hi', 'model': 'codingdude-test:echo'},
        headers=auth(),
        timeout=30,
    )
    assert r.status_code == 200, r.text
    run_id = r.json()['run_id']

    events = collect_sse(base, run_id)
    types = [e['type'] for e in events]
    assert 'RUN_STARTED' in types
    assert 'RUN_FINISHED' in types
    contents = ''.join(
        e.get('delta', '') for e in events if e['type'] == 'TEXT_MESSAGE_CONTENT'
    )
    assert 'worker-echo-ok' in contents
    # The worker shares the DB, so the session has the full exchange now.
    messages = httpx.get(
        f'{base}/sessions/{session_id}/messages', headers=auth(), timeout=10
    ).json()
    assert len(messages) >= 2
    # R71 #263: turn one rode the executed kickoff (fresh workdir → greenfield),
    # but the UI route shows the user's own words, not the agent-facing block.
    user_texts = [
        p['content']
        for m in messages if m.get('kind') == 'request'
        for p in m.get('parts', []) if p.get('part_kind') == 'user-prompt'
    ]
    assert 'say hi' in user_texts
    assert not any(str(t).startswith('## Kickoff') for t in user_texts)


def test_cancel_kills_worker(server, tmp_path):
    app, base = server
    workdir = tmp_path / 'proj3'
    workdir.mkdir()
    session_id = create_session(base, workdir)
    r = httpx.post(
        f'{base}/sessions/{session_id}/runs',
        json={'prompt': 'ponder', 'model': 'codingdude-test:sleep'},
        headers=auth(),
        timeout=30,
    )
    run_id = r.json()['run_id']
    # Give the worker time to connect, then cancel.
    time.sleep(3)
    r = httpx.delete(f'{base}/runs/{run_id}', headers=auth(), timeout=10)
    assert r.status_code == 200
    events = collect_sse(base, run_id, timeout=10)
    assert events[-1]['type'] == 'RUN_CANCELLED'
    # Server is still alive afterwards.
    assert httpx.get(f'{base}/health', timeout=5).status_code == 200


def test_worker_crash_leaves_session_resumable(server, tmp_path):
    app, base = server
    workdir = tmp_path / 'proj4'
    workdir.mkdir()
    session_id = create_session(base, workdir)

    # First run completes and persists.
    r = httpx.post(
        f'{base}/sessions/{session_id}/runs',
        json={'prompt': 'say hi', 'model': 'codingdude-test:echo'},
        headers=auth(),
        timeout=30,
    )
    collect_sse(base, r.json()['run_id'])

    # Second run: hard-kill the worker mid-flight (a crash, not a cancel).
    r = httpx.post(
        f'{base}/sessions/{session_id}/runs',
        json={'prompt': 'ponder', 'model': 'codingdude-test:sleep'},
        headers=auth(),
        timeout=30,
    )
    run_id = r.json()['run_id']
    time.sleep(3)
    worker = app.state.channels[run_id].worker
    worker.kill()
    worker.wait(timeout=10)

    # The Session survives with its prior turns; server stays healthy.
    messages = httpx.get(
        f'{base}/sessions/{session_id}/messages', headers=auth(), timeout=10
    )
    assert messages.status_code == 200
    assert len(messages.json()) >= 2
    assert httpx.get(f'{base}/health', timeout=5).status_code == 200


def test_interactive_approval_roundtrip(server, tmp_path):
    """Gate → GATE_REQUEST over SSE → approve → run completes."""
    import time as _t

    app, base = server
    workdir = tmp_path / 'proj5'
    workdir.mkdir()
    session_id = create_session(base, workdir)
    r = httpx.post(
        f'{base}/sessions/{session_id}/runs',
        json={'prompt': 'run the gated thing', 'model': 'codingdude-test:gated'},
        headers=auth(),
        timeout=30,
    )
    run_id = r.json()['run_id']

    seen = []
    decision_sent = {'done': False}
    with httpx.stream(
        'GET', f'{base}/runs/{run_id}/events', headers=auth(), timeout=30
    ) as resp:
        for line in resp.iter_lines():
            if not line.startswith('data: '):
                continue
            event = json.loads(line.removeprefix('data: '))
            seen.append(event)
            if event['type'] == 'GATE_REQUEST' and not decision_sent['done']:
                _t.sleep(0.2)  # let the worker settle into its wait
                rr = httpx.post(
                    f'{base}/runs/{run_id}/approve',
                    json={'decision': 'approve'},
                    headers=auth(),
                    timeout=10,
                )
                assert rr.status_code == 200, rr.text
                decision_sent['done'] = True
            if event['type'] in TERMINAL_EVENTS:
                break

    types = [e['type'] for e in seen]
    assert 'GATE_REQUEST' in types
    assert types[-1] == 'RUN_FINISHED'
    contents = ''.join(e.get('delta', '') for e in seen if e['type'] == 'TEXT_MESSAGE_CONTENT')
    assert 'gated-ran' in contents


def test_passwordless_local_auth_grants_session(server):
    app, base = server
    # No cookie -> unauthorized.
    assert httpx.get(f'{base}/sessions?workdir=/', timeout=5).status_code == 401
    # A same-origin local browser gets a session with no secret at all.
    r = httpx.post(f'{base}/auth/local', headers={'sec-fetch-site': 'same-origin'}, timeout=5)
    assert r.status_code == 200
    cookie = r.cookies.get('cd_session')
    assert cookie
    # The issued cookie authorizes normal endpoints.
    r2 = httpx.get(
        f'{base}/sessions?workdir=/', cookies={'cd_session': cookie}, timeout=5
    )
    assert r2.status_code == 200


def test_passwordless_grant_rejects_cross_site_and_rebinding(server):
    app, base = server
    # Cross-site fetch (CSRF vector).
    r = httpx.post(
        f'{base}/auth/local', headers={'sec-fetch-site': 'cross-site'}, timeout=5
    )
    assert r.status_code == 403
    # Foreign Origin claiming same-origin.
    r = httpx.post(
        f'{base}/auth/local',
        headers={'sec-fetch-site': 'same-origin', 'origin': 'https://evil.example'},
        timeout=5,
    )
    assert r.status_code == 403
    # DNS rebinding: attacker domain resolving to 127.0.0.1.
    r = httpx.post(
        f'{base}/auth/local',
        headers={'sec-fetch-site': 'same-origin', 'host': 'evil.example'},
        timeout=5,
    )
    assert r.status_code == 403
    # No Sec-Fetch attestation (old browser or non-browser client).
    r = httpx.post(f'{base}/auth/local', timeout=5)
    assert r.status_code == 403


def test_passwordless_grant_allows_typed_url(server):
    app, base = server
    r = httpx.post(f'{base}/auth/local', headers={'sec-fetch-site': 'none'}, timeout=5)
    assert r.status_code == 200


def test_token_stable_across_restarts(tmp_path):
    from codingdude.server import load_or_create_token

    home = tmp_path / 'home'
    t1 = load_or_create_token(home)
    t2 = load_or_create_token(home)
    assert t1 == t2
    assert (home / 'server-token').read_text(encoding='utf-8').strip() == t1


def test_second_run_supersedes_live_run_for_session(server, tmp_path):
    app, base = server
    workdir = tmp_path / 'proj5'
    workdir.mkdir()
    session_id = create_session(base, workdir)
    r1 = httpx.post(
        f'{base}/sessions/{session_id}/runs',
        json={'prompt': 'first', 'model': 'codingdude-test:sleep'},
        headers=auth(),
        timeout=30,
    ).json()['run_id']
    time.sleep(3)
    # A second run for the same session must cancel the first worker.
    r2 = httpx.post(
        f'{base}/sessions/{session_id}/runs',
        json={'prompt': 'resume', 'model': 'codingdude-test:echo'},
        headers=auth(),
        timeout=30,
    ).json()['run_id']
    assert r2 != r1
    events = collect_sse(base, r1, timeout=15)
    assert events[-1]['type'] == 'RUN_CANCELLED'


def test_session_list_includes_context_fields(server, tmp_path):
    app, base = server
    workdir = tmp_path / 'ctx-proj'
    workdir.mkdir()
    session_id = create_session(base, workdir)
    app.state.db.update_session_context(session_id, 96_000, 200_000)
    r = httpx.get(
        f'{base}/sessions', params={'workdir': str(workdir)},
        headers=auth(), timeout=10,
    )
    assert r.status_code == 200
    row = r.json()[0]
    assert row['context_tokens'] == 96_000
    assert row['context_limit'] == 200_000


def test_run_alive_watchdog_probe(server, tmp_path):
    """/runs/{id}/alive (R2): true while the worker runs, false afterwards.

    A reconnecting UI uses this to choose between reattaching the stream and
    concluding the run finished while it was detached.
    """
    app, base = server
    workdir = tmp_path / 'proj-alive'
    workdir.mkdir()
    session_id = create_session(base, workdir)
    r = httpx.post(
        f'{base}/sessions/{session_id}/runs',
        json={'prompt': 'ponder', 'model': 'codingdude-test:sleep'},
        headers=auth(),
        timeout=30,
    )
    run_id = r.json()['run_id']
    time.sleep(3)
    alive = httpx.get(f'{base}/runs/{run_id}/alive', headers=auth(), timeout=10)
    assert alive.status_code == 200
    assert alive.json() == {'alive': True, 'prompt': 'ponder'}

    app.state.channels[run_id].worker.kill()
    app.state.channels[run_id].worker.wait(timeout=10)
    dead = httpx.get(f'{base}/runs/{run_id}/alive', headers=auth(), timeout=10)
    assert dead.json() == {'alive': False}

    unknown = httpx.get(f'{base}/runs/no-such-run/alive', headers=auth(), timeout=10)
    assert unknown.json() == {'alive': False}


def test_session_notes_and_keep_endpoints(server, tmp_path):
    app, base = server
    session_id = create_session(base, tmp_path / 'proj')
    h = auth()

    r = httpx.post(
        f'{base}/sessions/{session_id}/keep', json={'keep': True}, headers=h, timeout=10
    )
    assert r.status_code == 200
    sessions = httpx.get(
        f'{base}/sessions', params={'workdir': str(tmp_path / 'proj')},
        headers=h, timeout=10,
    ).json()
    assert sessions[0]['keep_for_evals'] is True

    r = httpx.post(
        f'{base}/sessions/{session_id}/notes',
        json={'content': 'off the rails', 'run_id': 'r1', 'offset_s': 4.5},
        headers=h, timeout=10,
    )
    assert r.status_code == 200
    notes = httpx.get(
        f'{base}/sessions/{session_id}/notes', headers=h, timeout=10
    ).json()
    assert len(notes) == 1
    assert notes[0]['content'] == 'off the rails'
    assert notes[0]['offset_s'] == 4.5


def test_render_capture_persists_to_db_and_appears_in_renders(server, tmp_path):
    """R1 gap closed: a render written during a run is recorded in the DB
    (with captured_at provenance) and merged into /sessions/{id}/renders."""
    app, base = server
    workdir = tmp_path / 'proj-render'
    workdir.mkdir()
    session_id = create_session(base, workdir)
    r = httpx.post(
        f'{base}/sessions/{session_id}/runs',
        json={'prompt': 'make a screenshot', 'model': 'codingdude-test:echo'},
        headers=auth(),
        timeout=30,
    )
    run_id = r.json()['run_id']
    collect_sse(base, run_id)

    # Simulate the capture hook firing mid-run (same event the shell hook emits).
    png = workdir / 'shot.png'
    png.write_bytes(b'\x89PNG fake')

    app.state.channels.get(run_id)  # channel may be reaped post-terminal; fine
    from codingdude.db import Database

    db = Database.connect(tmp_path / 'home')
    db.record_render(
        session_id, 'shot.png', bytes_=png.stat().st_size, mtime=int(png.stat().st_mtime),
    )

    data = httpx.get(
        f'{base}/sessions/{session_id}/renders', headers=auth(), timeout=10
    ).json()
    render = next(r for r in data['renders'] if r['path'] == 'shot.png')
    assert render['captured_at']
    assert render['bytes'] == png.stat().st_size


def test_sse_reattach_mid_run(server, tmp_path):
    """R2 gap closed (live transport E2E): drop the SSE stream mid-run,
    confirm /alive is still true, reattach, and still receive the terminal
    event — the reconnect path the browser relies on."""
    app, base = server
    workdir = tmp_path / 'proj-reattach'
    workdir.mkdir()
    session_id = create_session(base, workdir)
    r = httpx.post(
        f'{base}/sessions/{session_id}/runs',
        json={'prompt': 'ponder', 'model': 'codingdude-test:sleep'},
        headers=auth(),
        timeout=30,
    )
    run_id = r.json()['run_id']
    time.sleep(3)

    # First consumer connects, then deliberately drops without a terminal event.
    stream = httpx.stream(
        'GET', f'{base}/runs/{run_id}/events', headers=auth(), timeout=10
    )
    with stream as resp:
        assert resp.status_code == 200
        for line in resp.iter_lines():
            if line.startswith('data: '):
                break  # saw the first event; now abandon the connection

    # Probe says the run is still alive → the UI should reattach, not conclude.
    alive = httpx.get(f'{base}/runs/{run_id}/alive', headers=auth(), timeout=10)
    assert alive.json() == {'alive': True, 'prompt': 'ponder'}

    # Reattach: a second consumer gets the stream and receives the terminal
    # event once the run ends (cancelled below mid-sleep).
    def cancel_soon() -> None:
        time.sleep(1)
        httpx.delete(f'{base}/runs/{run_id}', headers=auth(), timeout=10)

    import threading as _threading

    _threading.Thread(target=cancel_soon).start()
    events = []
    with httpx.stream(
        'GET', f'{base}/runs/{run_id}/events', headers=auth(), timeout=20
    ) as resp:
        for line in resp.iter_lines():
            if line.startswith('data: '):
                event = json.loads(line.removeprefix('data: '))
                events.append(event)
                if event.get('type') in TERMINAL_EVENTS:
                    break
    assert events, 'reattached stream produced no events'
    assert events[-1]['type'] == 'RUN_CANCELLED'


def test_review_route_delegates_to_worker_subprocess(server, tmp_path):
    """ADR-0002: POST /sessions/{id}/review runs the review in a worker
    subprocess, never an Engine inside the server process."""
    import httpx

    app, base = server
    home = tmp_path / 'home'
    (home / 'config.toml').write_text(
        '[models]\nsubagent = "codingdude-test:echo"\n', encoding='utf-8'
    )
    w = tmp_path / 'proj'
    w.mkdir()
    r = httpx.post(
        f'{base}/sessions', json={'workdir': str(w)}, headers=auth(), timeout=10
    )
    session_id = r.json()['session_id']
    r = httpx.post(
        f'{base}/sessions/{session_id}/review', headers=auth(), timeout=120
    )
    assert r.status_code == 200, r.text
    assert 'worker-echo-ok' in r.json()['findings']


def test_worker_exit_reaps_channel_and_settles_late_consumer(server, tmp_path):
    """R31: when a worker exits, the server must notice, reap the channel, and
    give any waiting consumer a terminal event — the UI must never wait on a
    dead run (live symptom: 'still working' for 300s+ after the worker died)."""
    import time as _t

    app, base = server
    workdir = tmp_path / 'proj Reaper'
    workdir.mkdir()
    session_id = create_session(base, workdir)
    r = httpx.post(
        f'{base}/sessions/{session_id}/runs',
        json={'prompt': 'say hi', 'model': 'codingdude-test:echo'},
        headers=auth(),
        timeout=30,
    )
    r.json()['run_id']  # worker pid not needed; reap is server-side
    deadline = _t.time() + 30
    active = None
    while _t.time() < deadline:
        active = httpx.get(f'{base}/runs/active', headers=auth(), timeout=10).json()
        if not active:
            break
        _t.sleep(0.3)
    assert active == [], f'channel not reaped after worker exit: {active}'


def test_sse_broadcast_two_consumers_both_get_terminal(server, tmp_path):
    """R31: two attached consumers (two tabs) must BOTH see the full stream.
    A single-consumer queue let one tab steal RUN_FINISHED and leave the
    other tab's UI 'still working' forever."""
    app, base = server
    workdir = tmp_path / 'proj broadcast'
    workdir.mkdir()
    session_id = create_session(base, workdir)
    r = httpx.post(
        f'{base}/sessions/{session_id}/runs',
        json={'prompt': 'say hi', 'model': 'codingdude-test:echo'},
        headers=auth(),
        timeout=30,
    )
    run_id = r.json()['run_id']

    import threading

    results: list[list[dict]] = [[], []]

    def consume(slot: int) -> None:
        results[slot] = collect_sse(base, run_id, timeout=30)

    threads = [threading.Thread(target=consume, args=(i,)) for i in range(2)]
    for th in threads:
        th.start()
        time.sleep(0.3)  # stagger attaches so the second joins mid-stream
    for th in threads:
        th.join(timeout=45)
        assert not th.is_alive()

    for events in results:
        types = [e['type'] for e in events]
        assert 'RUN_STARTED' in types, types
        assert types[-1] == 'RUN_FINISHED', types


def test_active_runs_excludes_terminal_delivered_runs(server):
    """A worker draining its post-run tail is alive but the run is over: the
    UI must not show the stop button for a run whose terminal already landed
    (live symptom: stop button flickering ~2min after 'finished')."""
    import subprocess as sp

    from codingdude.server import RunChannel

    app, base = server
    ch = RunChannel('run-tail', 'sess-tail', app.state.channels)
    ch.worker = sp.Popen(['python', '-c', 'import time; time.sleep(60)'])
    app.state.channels['run-tail'] = ch
    ch.push({'type': 'RUN_FINISHED'})
    try:
        active = httpx.get(f'{base}/runs/active', headers=auth(), timeout=10).json()
        assert 'run-tail' not in [a['run_id'] for a in active]
    finally:
        ch.worker.kill()
        ch.worker.wait()


def test_server_boot_reconciles_orphaned_runs(tmp_path):
    """R31: runs still 'running' in the DB when the server starts are marked
    'interrupted' at boot — a bounced run gets a deterministic end state."""
    from codingdude.db import Database

    home = tmp_path / 'home'
    db = Database.connect(home)
    sid = db.create_session(tmp_path / 'work')
    db.record_run_start('ghostRun', sid, pid=1)
    app = create_app(home=home, token='test-token', allow_testclient=True)
    del app
    db2 = Database.connect(home)
    assert db2.get_run('ghostRun')['status'] == 'interrupted'


def test_long_prompt_spawns_worker_via_prompt_file(server, tmp_path):
    """Windows caps a process command line at ~32k chars: a long prompt passed
    as --prompt argv made CreateProcess fail (WinError 206) and the run 500'd.
    Long prompts must travel via a prompt file instead."""
    app, base = server
    session_id = create_session(base, tmp_path / 'proj-longprompt')
    big = 'explain this code: ' + 'x' * 40_000
    r = httpx.post(
        f'{base}/sessions/{session_id}/runs',
        json={'prompt': big, 'model': 'codingdude-test:echo'},
        headers=auth(),
        timeout=30,
    )
    assert r.status_code == 200, r.text
    events = collect_sse(base, r.json()['run_id'], timeout=30)
    assert events[-1]['type'] == 'RUN_FINISHED'


def test_session_runs_endpoint_lists_recent_runs(server, tmp_path):
    """#77: run-output view data source — recent runs, newest first."""
    app, base = server
    sid = create_session(base, tmp_path / 'work')
    app.state.db.record_run_start('runX', sid, pid=7)
    r = httpx.get(f'{base}/sessions/{sid}/runs', headers=auth(), timeout=10)
    assert r.status_code == 200
    runs = r.json()
    assert [x['run_id'] for x in runs] == ['runX']
    assert runs[0]['status'] == 'running'
    assert runs[0]['worker_pid'] == 7


def test_session_trace_returns_last_n_from_large_trace(server, tmp_path):
    """#286 contract: /trace returns exactly the last `limit` events, in
    order, from a trace larger than one tail window (~200KB > 64KB). This
    pins the replay contract through the tail-read refactor — window growth
    must not shift, duplicate, or drop events at the boundary."""
    app, base = server
    home = tmp_path / 'home'
    sid = create_session(base, tmp_path / 'proj-trace')
    trace = home / 'traces' / f'{sid}.jsonl'
    trace.parent.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps({'type': 'EVT', 'i': i, 'pad': 'x' * 80}) for i in range(2000)]
    trace.write_text('\n'.join(lines) + '\n', encoding='utf-8')
    r = httpx.get(f'{base}/sessions/{sid}/trace?limit=50', headers=auth(), timeout=10)
    assert r.status_code == 200
    events = r.json()
    assert [e['i'] for e in events] == list(range(1950, 2000))


def test_session_trace_missing_file_is_empty_list(server, tmp_path):
    app, base = server
    sid = create_session(base, tmp_path / 'proj-trace-empty')
    r = httpx.get(f'{base}/sessions/{sid}/trace', headers=auth(), timeout=10)
    assert r.status_code == 200
    assert r.json() == []


def test_boot_prunes_week_old_stderr_logs(tmp_path):
    """R72 #264: stderr captures are pruned after 7 days at boot. The shipped
    sweep had no proof; an aged capture must be removed while a fresh one
    survives the same boot."""
    import os
    import time

    home = tmp_path / 'home'
    logs = home / 'logs'
    logs.mkdir(parents=True)
    old = logs / 'worker-aged.stderr.log'
    fresh = logs / 'worker-current.stderr.log'
    old.write_text('Traceback (most recent call last): ...', encoding='utf-8')
    fresh.write_text('', encoding='utf-8')
    week_ago = time.time() - 8 * 86_400
    os.utime(old, (week_ago, week_ago))
    create_app(home=home, token='test-token', allow_testclient=True)
    assert not old.exists(), 'aged stderr capture was not pruned'
    assert fresh.exists(), 'fresh stderr capture was wrongly pruned'


def test_run_captures_worker_stderr_to_file(server, tmp_path):
    """R72 #264: the worker's stderr must land in logs/worker-{run_id}.stderr.log
    so a pre-boot death (exit 1, zero worker-log lines) leaves evidence for the
    RUN_ERROR the reaper synthesizes."""
    app, base = server
    home = tmp_path / 'home'
    session_id = create_session(base, tmp_path / 'proj-stderr')
    r = httpx.post(
        f'{base}/sessions/{session_id}/runs',
        json={'prompt': 'say hi', 'model': 'codingdude-test:echo'},
        headers=auth(),
        timeout=30,
    )
    run_id = r.json()['run_id']
    events = collect_sse(base, run_id)
    assert events[-1]['type'] == 'RUN_FINISHED'
    stderr_log = home / 'logs' / f'worker-{run_id}.stderr.log'
    assert stderr_log.exists(), 'worker stderr file was not created at spawn'


def test_run_id_never_leads_with_dash(server, tmp_path, monkeypatch):
    """Regression (worker exit code 2): token_urlsafe can emit a leading '-',
    making argv `--run-id -x...` an argparse usage error — the worker died
    before its first log line, surfacing as 'worker exited unexpectedly
    (code 2) without finishing the run'."""
    import secrets as _secrets

    from codingdude import server as server_mod

    app, base = server
    session_id = create_session(base, tmp_path / 'proj-dashid')
    orig = _secrets.token_urlsafe
    calls = {'n': 0}

    def sometimes_dash(nbytes):
        calls['n'] += 1
        if calls['n'] <= 2:
            return '-' + orig(nbytes - 1)  # always a leading dash first
        return orig(nbytes)

    monkeypatch.setattr(server_mod.secrets, 'token_urlsafe', sometimes_dash)
    r = httpx.post(
        f'{base}/sessions/{session_id}/runs',
        json={'prompt': 'say hi', 'model': 'codingdude-test:echo'},
        headers=auth(),
        timeout=30,
    )
    assert r.status_code == 200, r.text
    run_id = r.json()['run_id']
    assert not run_id.startswith('-')
    assert calls['n'] >= 3  # the dash ids were rejected and regenerated
    events = collect_sse(base, run_id, timeout=30)
    assert events[-1]['type'] == 'RUN_FINISHED'


def test_terminal_status_always_in_db_check_set():
    """Regression: _terminal_status returned 'cancelled' for RUN_CANCELLED,
    but the runs CHECK constraint only allows running/completed/failed/
    gate_aborted/interrupted — so every user-cancelled run crashed the
    reaper with 'CHECK constraint failed' (other-system startup defect)."""
    from types import SimpleNamespace

    from codingdude.server import _terminal_status

    allowed = {'running', 'completed', 'failed', 'gate_aborted', 'interrupted'}
    for terminal in TERMINAL_EVENTS:
        channel = SimpleNamespace(history=[{'type': terminal}])
        assert _terminal_status(channel) in allowed, (
            f'{terminal} maps to a status outside the runs CHECK set'
        )


def test_stderr_hint_drops_mcp_startup_chatter():
    """#287: the reaper's RUN_ERROR hint must not serve MCP-server startup
    banners as the cause of a worker death — the stderr tail is dominated by
    child-process chatter (chrome-devtools temp-dir notice, CodeGraph
    banner, Go-style log lines, CLI arg warnings), which is noise."""
    from codingdude.server import _stderr_hint

    tail = '\n'.join([
        'time=2026-11-05T15:44:59.242 level=INFO msg="server session ended"',
        'chrome-devtools-mcp is restricted to the OS temp directory',
        'Unknown arguments: --updateChecks',
        'CodeGraph MCP server v1.5.0 listening on stdio',
    ])
    assert _stderr_hint(tail) == ''


def test_stderr_hint_keeps_worker_failure_evidence():
    """#287: real worker failure evidence survives the filter — tracebacks
    and import errors are exactly what the hint exists to surface."""
    from codingdude.server import _stderr_hint

    tail = '\n'.join([
        'time=2026-11-05T15:44:59.242 level=INFO msg="server session ended"',
        'Traceback (most recent call last):',
        '  File "worker.py", line 1, in <module>',
        'ImportError: cannot import name x',
    ])
    hint = _stderr_hint(tail)
    assert 'Traceback' in hint
    assert 'ImportError' in hint
    assert 'server session ended' not in hint


# ---- #239: server errors must reach logs/server.log, not just stdout ----


def test_unhandled_route_error_is_logged_with_traceback(server, caplog):
    """#239: an unhandled exception in a request handler gets a
    REQUEST_FAILED ERROR record (with traceback) on the server logger, so it
    lands in logs/server.log via the root file handler."""
    import logging

    app, base = server

    from starlette.routing import Route

    async def boom(request):
        raise RuntimeError('kaboom-diagnostic')

    # Insert before the '/' static mount, which would otherwise swallow it.
    app.router.routes.insert(0, Route('/boom-test', boom))

    with caplog.at_level(logging.ERROR, logger='codingdude.server'):
        r = httpx.get(f'{base}/boom-test', headers=auth(), timeout=10)
    assert r.status_code == 500
    failed = [rec for rec in caplog.records if 'REQUEST_FAILED' in rec.message]
    assert failed, 'no REQUEST_FAILED record for the failing request'
    assert 'GET' in failed[0].message and 'boom-test' in failed[0].message
    assert failed[0].exc_info, 'record carries no traceback'


def test_configure_file_logging_writes_server_log(tmp_path):
    """#239: the file-logging setup attaches a server.log handler to the root
    logger, so records from any codingdude logger persist to disk."""
    import logging

    from codingdude.server import configure_file_logging

    handler = configure_file_logging(tmp_path)
    try:
        logging.getLogger('codingdude.server').info('PROBE_LINE xyzzy')
    finally:
        handler.flush()
        logging.getLogger().removeHandler(handler)
    text = (tmp_path / 'server.log').read_text(encoding='utf-8')
    assert 'PROBE_LINE xyzzy' in text
    assert any(h for h in logging.getLogger().handlers if h is handler) is False


def _answer(base: str, run_id: str, answers: dict, path_prefix: str = '') -> dict:
    r = httpx.post(
        f'{base}{path_prefix}/runs/{run_id}/ask',
        json={'answers': answers},
        headers=auth(),
        timeout=10,
    )
    assert r.status_code == 200, r.text
    return r.json()


def test_two_ask_user_roundtrip(server, tmp_path):
    """ask_user ×2 -> both answered via POST /ask -> run finishes, model saw both.

    Regression seam for the 2026-11-08 live failure (run bgLc0JzgEDs): the
    worker parked on the second ask_user future until Stop. Proves the whole
    server-side delivery chain (endpoint -> channel.inbox -> ws pump -> worker
    reader -> pending_ask future) for SEQUENTIAL asks, not just the first.
    """
    app, base = server
    workdir = tmp_path / 'ask-proj'
    session_id = create_session(base, workdir)
    r = httpx.post(
        f'{base}/sessions/{session_id}/runs',
        json={'prompt': 'ask me two things', 'model': 'codingdude-test:ask2',
              'long_run': 'unattended'},
        headers=auth(),
        timeout=30,
    )
    assert r.status_code == 200, r.text
    run_id = r.json()['run_id']

    seen = []
    asks_answered = set()
    with httpx.stream(
        'GET', f'{base}/runs/{run_id}/events', headers=auth(), timeout=30
    ) as resp:
        for line in resp.iter_lines():
            if not line.startswith('data: '):
                continue
            event = json.loads(line.removeprefix('data: '))
            seen.append(event)
            if event['type'] == 'ASK_USER':
                questions = event.get('questions') or []
                for q in questions:
                    if q.get('question') == 'q-one?' and 'q-one?' not in asks_answered:
                        asks_answered.add('q-one?')
                        time.sleep(0.2)
                        _answer(base, run_id, {'q-one?': 'a-one'})
                    elif q.get('question') == 'q-two?' and 'q-two?' not in asks_answered:
                        asks_answered.add('q-two?')
                        time.sleep(0.2)
                        _answer(base, run_id, {'q-two?': 'a-two'})
            if event['type'] in TERMINAL_EVENTS:
                break

    types = [e['type'] for e in seen]
    assert types.count('ASK_USER') == 2, types
    assert asks_answered == {'q-one?', 'q-two?'}
    assert types[-1] == 'RUN_FINISHED', types
    contents = ''.join(
        e.get('delta', '') for e in seen if e['type'] == 'TEXT_MESSAGE_CONTENT'
    )
    assert 'ask2-ok' in contents, contents


def test_ask_answer_via_api_prefix(server, tmp_path):
    """Second answer posted the way the browser does (/api/... prefix, after an
    idle gap) -> middleware strips the prefix and the worker still resolves."""
    app, base = server
    workdir = tmp_path / 'ask-proj-prefix'
    session_id = create_session(base, workdir)
    r = httpx.post(
        f'{base}/sessions/{session_id}/runs',
        json={'prompt': 'ask me two things', 'model': 'codingdude-test:ask2'},
        headers=auth(),
        timeout=30,
    )
    run_id = r.json()['run_id']

    seen = []
    with httpx.stream(
        'GET', f'{base}/runs/{run_id}/events', headers=auth(), timeout=30
    ) as resp:
        for line in resp.iter_lines():
            if not line.startswith('data: '):
                continue
            event = json.loads(line.removeprefix('data: '))
            seen.append(event)
            if event['type'] == 'ASK_USER':
                questions = [q.get('question') for q in (event.get('questions') or [])]
                if 'q-one?' in questions:
                    _answer(base, run_id, {'q-one?': 'a-one'})
                elif 'q-two?' in questions:
                    time.sleep(1.0)  # idle gap, like a human reading the card
                    _answer(base, run_id, {'q-two?': 'a-two'}, path_prefix='/api')
            if event['type'] in TERMINAL_EVENTS:
                break

    contents = ''.join(
        e.get('delta', '') for e in seen if e['type'] == 'TEXT_MESSAGE_CONTENT'
    )
    assert 'ask2-ok' in contents, contents


# ---- #305: model-request timeout resilience (single worker auto-resume) ----


def test_worker_auto_resumes_once_after_model_timeout(server, tmp_path):
    """#305: the live long-run failure (run WwDMwohNfhU, 2026-11-09): the
    model request stalled and the whole run died with RUN_ERROR "Request
    timed out.". pydantic-ai retries cover tool failures only — transport
    timeouts are explicitly not retried (ModelSettings timeout=300,
    run_pipeline.py). The worker must resume ONCE with a continuation
    prompt and finish, and the resumed run must keep the session row the
    first attempt's husk cleanup deleted."""
    app, base = server
    session_id = create_session(base, tmp_path / 'proj-timeout-once')
    r = httpx.post(
        f'{base}/sessions/{session_id}/runs',
        json={'prompt': 'do the thing', 'model': 'codingdude-test:timeout-once'},
        headers=auth(),
        timeout=30,
    )
    assert r.status_code == 200, r.text
    run_id = r.json()['run_id']

    events = collect_sse(base, run_id, timeout=30)
    types = [e['type'] for e in events]
    assert types.count('AUTO_RESUMED') == 1, types
    assert types[-1] == 'RUN_FINISHED', types
    contents = ''.join(
        e.get('delta', '') for e in events if e['type'] == 'TEXT_MESSAGE_CONTENT'
    )
    assert 'timeout-recovered' in contents
    # The resumed run re-enters engine.run with the same session id after
    # attempt 1 deleted the fresh empty session — the row must exist again.
    assert app.state.db.session_workdir(session_id) is not None


def test_worker_reports_error_after_second_timeout(server, tmp_path):
    """#305: the resume is bounded — a second timeout is terminal (RUN_ERROR
    with the original message), never another resume loop."""
    app, base = server
    session_id = create_session(base, tmp_path / 'proj-timeout-always')
    r = httpx.post(
        f'{base}/sessions/{session_id}/runs',
        json={'prompt': 'do the thing', 'model': 'codingdude-test:timeout-always'},
        headers=auth(),
        timeout=30,
    )
    run_id = r.json()['run_id']

    events = collect_sse(base, run_id, timeout=30)
    types = [e['type'] for e in events]
    assert types.count('AUTO_RESUMED') == 1, types
    assert events[-1]['type'] == 'RUN_ERROR', types
    assert 'timed out' in str(events[-1].get('message', '')).lower()


def test_tool_origin_timeout_text_does_not_resume(server, tmp_path):
    """#305 post-push review pin: the resume predicate matches the
    model-request family only. A tool-origin failure whose text embeds a
    timeout ("command timed out after 300s") is R25 tool territory — the
    worker must NOT burn its single resume on it (no AUTO_RESUMED; terminal
    RUN_ERROR directly)."""
    app, base = server
    session_id = create_session(base, tmp_path / 'proj-tool-timeout-text')
    r = httpx.post(
        f'{base}/sessions/{session_id}/runs',
        json={
            'prompt': 'do the thing',
            'model': 'codingdude-test:tool-timeout-text',
        },
        headers=auth(),
        timeout=30,
    )
    run_id = r.json()['run_id']

    events = collect_sse(base, run_id, timeout=30)
    types = [e['type'] for e in events]
    assert types.count('AUTO_RESUMED') == 0, types
    assert events[-1]['type'] == 'RUN_ERROR', types
    assert 'command timed out' in str(events[-1].get('message', ''))


def test_terminal_trace_events_carry_run_id(server, tmp_path):
    """#305 hygiene: R31 provenance — terminal trace events (RUN_FINISHED
    etc.) were the only un-stamped events in the session trace, which broke
    run-scoped trace queries during the live long-run post-mortem."""
    app, base = server
    home = tmp_path / 'home'
    session_id = create_session(base, tmp_path / 'proj-termstamp')
    r = httpx.post(
        f'{base}/sessions/{session_id}/runs',
        json={'prompt': 'say hi', 'model': 'codingdude-test:echo'},
        headers=auth(),
        timeout=30,
    )
    run_id = r.json()['run_id']
    collect_sse(base, run_id)

    trace = (home / 'traces' / f'{session_id}.jsonl').read_text(encoding='utf-8')
    terminals = [
        json.loads(line) for line in trace.splitlines()
        if line.strip() and json.loads(line).get('type') in TERMINAL_EVENTS
    ]
    assert terminals, 'no terminal events in trace'
    assert all(t.get('run_id') == run_id for t in terminals), terminals


def test_failed_run_records_nonzero_exit_code(server, tmp_path):
    """#305 hygiene: the reaper must not overwrite the worker's truthful end
    code with the process code — a delivered terminal means the worker exits
    0 even when the run failed, and the live row showed status=failed with
    exit_code=0 (run WwDMwohNfhU). A failed run must read exit_code 1."""
    app, base = server
    session_id = create_session(base, tmp_path / 'proj-exitcode')
    r = httpx.post(
        f'{base}/sessions/{session_id}/runs',
        json={'prompt': 'do the thing', 'model': 'codingdude-test:timeout-always'},
        headers=auth(),
        timeout=30,
    )
    run_id = r.json()['run_id']
    collect_sse(base, run_id)

    deadline = time.time() + 30
    row: dict = {}
    while time.time() < deadline:
        row = app.state.db.get_run(run_id) or {}
        if row.get('status') == 'failed' and row.get('exit_code') is not None:
            break
        time.sleep(0.3)
    assert row.get('status') == 'failed', row
    assert row.get('exit_code') == 1, row


def _git_project(path: Path) -> Path:
    import subprocess

    path.mkdir()
    (path / 'shared.txt').write_text('base\n', encoding='utf-8')
    for args in (['init', '-b', 'main'], ['config', 'user.name', 't'],
                 ['config', 'user.email', 't@t'], ['add', '.'], ['commit', '-m', 'init']):
        subprocess.run(['git', *args], cwd=path, check=True, capture_output=True)
    return path


def _start(base, session_id, **body):
    return httpx.post(f'{base}/sessions/{session_id}/runs', json=body, headers=auth(), timeout=60)


def _until(what, timeout=45):
    deadline = time.monotonic() + timeout
    while not (value := what()):
        assert time.monotonic() < deadline, 'timed out'
        time.sleep(0.1)
    return value


def test_two_sessions_change_the_same_file_at_the_same_time(server, tmp_path):
    """#504: both live at once, both write shared.txt, neither sees the other's."""
    from concurrent.futures import ThreadPoolExecutor

    app, base = server
    project = _git_project(tmp_path / 'side')
    ids = {word: create_session(base, project) for word in ('apple', 'pear')}
    with ThreadPoolExecutor() as pool:  # the same moment
        started = {word: r.json() for word, r in zip(ids, pool.map(
            lambda w: _start(base, ids[w], prompt=f'write {w}', yolo=True,
                             model='codingdude-test:side-by-side'), ids), strict=True)}
    copies = [word for word in ids if started[word]['copy']]
    assert len(copies) == 1, started
    second, = copies
    first, = set(ids) - {second}
    copy = project / started[second]['copy']['path']

    _until(lambda: (project / 'shared.txt').read_text().strip() == first
           and (copy / 'shared.txt').read_text().strip() == second)
    active = httpx.get(f'{base}/runs/active', headers=auth(), timeout=10).json()
    assert {r['session_id'] for r in active} == set(ids.values())
    (tmp_path / 'home' / 'go').touch()

    for word in ids:
        events = collect_sse(base, started[word]['run_id'])
        said = ''.join(e.get('delta', '') for e in events)
        assert events[-1]['type'] == 'RUN_FINISHED', events[-1]
        assert word in said, said
        assert ({*ids} - {word}).pop() not in said

    # both still belong to the project, and only the second names a copy
    listed = httpx.get(f'{base}/sessions', params={'workdir': str(project)},
                       headers=auth(), timeout=10).json()
    assert {s['session_id']: bool(s['copy']) for s in listed} == {
        ids[first]: False, ids[second]: True}
    # the panels show the session's own files
    for word in ids:
        got = httpx.get(f'{base}/sessions/{ids[word]}/file', params={'path': 'shared.txt'},
                        headers=auth(), timeout=10).json()
        assert got['content'].strip() == word


def test_a_second_session_without_git_is_refused_and_frees_nothing(server, tmp_path):
    app, base = server
    plain = tmp_path / 'plain'
    a, b = create_session(base, plain), create_session(base, plain)
    run = _start(base, a, prompt='x', model='codingdude-test:sleep').json()['run_id']
    refused = _start(base, b, prompt='x', model='codingdude-test:echo')
    assert refused.status_code == 409 and 'another session' in refused.json()['detail']
    httpx.delete(f'{base}/runs/{run}', headers=auth(), timeout=10)
    assert _start(base, b, prompt='x', model='codingdude-test:echo').json()['copy'] is None


def test_an_unused_copy_is_removed_after_its_run(server, tmp_path):
    app, base = server
    project = _git_project(tmp_path / 'unused')
    a, b = create_session(base, project), create_session(base, project)
    run = _start(base, a, prompt='x', model='codingdude-test:sleep').json()['run_id']
    beside = _start(base, b, prompt='x', model='codingdude-test:echo').json()
    copy = project / beside['copy']['path']
    assert collect_sse(base, beside['run_id'])[-1]['type'] == 'RUN_FINISHED'
    _until(lambda: not copy.exists())
    httpx.delete(f'{base}/runs/{run}', headers=auth(), timeout=10)


def test_active_runs_say_which_one_waits_and_events_are_numbered(server, tmp_path):
    app, base = server
    sid = create_session(base, tmp_path / 'waits')
    run = _start(base, sid, prompt='ask me', model='codingdude-test:ask2').json()['run_id']

    def waiting():
        rows = httpx.get(f'{base}/runs/active', headers=auth(), timeout=10).json()
        return next((r['waiting'] for r in rows if r['run_id'] == run), 'gone')

    _until(lambda: waiting() == 'ask')
    _answer(base, run, {'q-one?': 'a-one'})
    _until(lambda: [e for e in app.state.channels[run].history
                    if e['type'] == 'ASK_USER'][1:])
    _answer(base, run, {'q-two?': 'a-two'})
    _until(lambda: waiting() in ('', 'gone'))
    with httpx.stream('GET', f'{base}/runs/{run}/events', headers=auth(), timeout=30) as r:
        ids = [int(line[4:]) for line in r.iter_lines() if line.startswith('id: ')]
    assert ids == list(range(1, len(ids) + 1)) and len(ids) > 4


# ---- #505: messages to a session that is working ----


def _say(base, session_id, prompt, model='codingdude-test:listen', **body) -> dict:
    """What the chat sends: a message id, so a working session is not replaced."""
    r = httpx.post(
        f'{base}/sessions/{session_id}/runs',
        json={'prompt': prompt, 'model': model, 'message_id': f'id-{prompt}', **body},
        headers=auth(), timeout=30)
    assert r.status_code == 200, r.text
    return r.json()


def _spoken(events) -> str:
    return ''.join(e.get('delta', '') for e in events if e['type'] == 'TEXT_MESSAGE_CONTENT')


def _next_run(base, old, timeout=20) -> str:
    until = time.monotonic() + timeout
    while time.monotonic() < until:
        active = httpx.get(f'{base}/runs/active', headers=auth(), timeout=10).json()
        fresh = [r['run_id'] for r in active if r['run_id'] != old]
        if fresh:
            return fresh[0]
        time.sleep(0.05)
    raise AssertionError('no follow-up run started')


def _user_words(base, session_id) -> list[str]:
    raw = httpx.get(f'{base}/sessions/{session_id}/messages', headers=auth(), timeout=10).json()
    return [str(p['content']).split()[-1] for m in raw for p in m['parts']
            if p['part_kind'] == 'user-prompt']


def _wait_event(app, run_id, kind) -> None:
    for _ in range(300):
        if any(e['type'] == kind for e in list(app.state.channels[run_id].history)):
            return
        time.sleep(0.1)
    raise AssertionError(f'{kind} never came')


def test_message_reaches_the_working_run_without_stopping_it(server, tmp_path):
    app, base = server
    session_id = create_session(base, tmp_path / 'listen')
    first = _say(base, session_id, 'hold')
    assert 'queued' not in first
    # One before the worker is even connected, one in the middle of its answer.
    assert _say(base, session_id, 'early hold') == {'run_id': first['run_id'], 'queued': True}
    _wait_event(app, first['run_id'], 'TEXT_MESSAGE_CONTENT')
    assert _say(base, session_id, 'later')['queued'] is True
    (tmp_path / 'home' / 'go').touch()
    events = collect_sse(base, first['run_id'])
    assert events[-1]['type'] == 'RUN_FINISHED'
    assert _spoken(events).endswith('heard later')
    assert [e['id'] for e in events if e['type'] == 'USER_MESSAGE_STORED'] == ['id-early hold', 'id-later']
    assert _user_words(base, session_id) == ['hold', 'hold', 'later']


def test_message_during_a_question_is_not_its_answer(server, tmp_path):
    app, base = server
    session_id = create_session(base, tmp_path / 'asks')
    run_id = _say(base, session_id, 'start', model='codingdude-test:ask2')['run_id']
    _wait_event(app, run_id, 'ASK_USER')
    assert _say(base, session_id, 'a-one')['queued'] is True
    time.sleep(1)
    channel = app.state.channels[run_id]
    assert channel.waiting == 'ask' and 'id-a-one' in channel.unread
    for n, answer in enumerate(('a-one', 'a-two'), 1):
        while sum(e['type'] == 'ASK_USER' for e in list(channel.history)) < n:
            time.sleep(0.05)
        time.sleep(0.3)
        httpx.post(f'{base}/runs/{run_id}/ask', json={'answers': {'q': answer}},
                   headers=auth(), timeout=10)
    events = collect_sse(base, run_id)
    assert _spoken(events).endswith('ask2-ok')
    assert _user_words(base, session_id) == ['start', 'a-one']


def test_message_during_an_approval_does_not_approve(server, tmp_path):
    app, base = server
    session_id = create_session(base, tmp_path / 'gated')
    run_id = _say(base, session_id, 'start', model='codingdude-test:gated')['run_id']
    _wait_event(app, run_id, 'GATE_REQUEST')
    _say(base, session_id, 'approve')
    time.sleep(1)
    assert app.state.channels[run_id].waiting == 'gate'
    httpx.post(f'{base}/runs/{run_id}/approve', json={'decision': 'deny'},
               headers=auth(), timeout=10)
    events = collect_sse(base, run_id)
    assert [e['decision'] for e in events if e['type'] == 'GATE_RESOLVED'] == ['deny']
    assert _user_words(base, session_id) == ['start', 'approve']


def test_messages_a_run_never_read_start_the_next_one(server, tmp_path):
    """Too late for the agent, but the server had taken them: nobody else will
    send them again."""
    app, base = server
    session_id = create_session(base, tmp_path / 'late')
    run_id = _say(base, session_id, 'hold')['run_id']
    _wait_event(app, run_id, 'TEXT_MESSAGE_CONTENT')
    channel = app.state.channels[run_id]
    channel.send_to_worker = lambda message: None  # the worker stopped listening
    _say(base, session_id, 'one')
    _say(base, session_id, 'two')
    (tmp_path / 'home' / 'go').touch()
    assert collect_sse(base, run_id)[-1]['type'] == 'RUN_FINISHED'
    events = collect_sse(base, _next_run(base, run_id))
    said = _spoken(events)
    if not said.endswith('heard two'):  # 'two' came after that run's end as well
        said += _spoken(collect_sse(base, _next_run(base, run_id)))
    assert said.endswith('heard two')
    assert _user_words(base, session_id) == ['hold', 'one', 'two']


def test_message_with_an_image_waits_for_its_own_run(server, tmp_path):
    app, base = server
    session_id = create_session(base, tmp_path / 'picture')
    run_id = _say(base, session_id, 'hold')['run_id']
    _wait_event(app, run_id, 'TEXT_MESSAGE_CONTENT')
    _say(base, session_id, 'look', image_b64='iVBORw0KGgo=')
    (tmp_path / 'home' / 'go').touch()
    assert 'look' not in _spoken(collect_sse(base, run_id))
    assert _next_run(base, run_id)


def test_stop_does_not_restart_with_waiting_messages(server, tmp_path):
    app, base = server
    session_id = create_session(base, tmp_path / 'stopped')
    run_id = _say(base, session_id, 'hold')['run_id']
    _wait_event(app, run_id, 'TEXT_MESSAGE_CONTENT')
    _say(base, session_id, 'more')
    httpx.delete(f'{base}/runs/{run_id}', headers=auth(), timeout=10)
    # Sent right after Stop: a run of its own, not a message to the dying one.
    (tmp_path / 'home' / 'go').touch()
    after = _say(base, session_id, 'after')
    assert after['run_id'] != run_id and 'queued' not in after
    assert _spoken(collect_sse(base, after['run_id'])).endswith('heard after')
    assert 'more' not in _user_words(base, session_id)
