"""Observe real business traffic and route it to an activated generative honeynet."""
import hashlib
import os
import re
import secrets
import sqlite3
import time

from fastapi.responses import JSONResponse, RedirectResponse
from starlette.concurrency import run_in_threadpool

from audit import export_queue
from audit.flow_evidence import observe_http
from research import presets
from research.bindings import HEADER, resolve
from research.lab import PROBES
from research.worker import automatic_enabled, enabled as async_adaptation, enqueue


def install_observer(app, lab_provider, engine_provider, *, allow_model):
    async def export_request(request, response, session):
        if export_queue.enabled() and not getattr(request.state, "employee_activity", None):
            route = getattr(request.scope.get("route"), "path", None)
            await run_in_threadpool(export_queue.observation, "web", "web.request", session,
                                    peer=request.client.host if request.client else "unknown",
                                    method=request.method, status=response.status_code, resource=route)

    @app.middleware('http')
    async def observe_business(request, call_next):
        path = request.url.path
        # Control tools never become attacker evidence; decoy routes collect themselves.
        if path.startswith(('/api/research', '/decoy/', '/v1/')) or path in ('/api/events', '/api/events/ingest', '/healthz', '/_preset-service/authorize'):
            return await call_next(request)
        preset_request = presets.enabled() and request.method == "GET" and path in presets.WEB_TOPICS
        started_ms = int(time.time() * 1000)
        lab = lab_provider()
        session = request.cookies.get('research_session', '')
        if not re.fullmatch('[a-f0-9]{32}', session):
            session = secrets.token_hex(16)
        explicit_entry = path == '/' and HEADER in request.headers
        if explicit_entry:
            try:
                binding = await run_in_threadpool(resolve, lab, request.headers[HEADER], entry="web")
            except KeyError:
                return JSONResponse({'error': '版本绑定无效'}, status_code=404)
            try:
                run = await run_in_threadpool(lab.active_for, session, preferred=binding['run'])
            except ValueError:
                return JSONResponse({'error': '会话已绑定'}, status_code=409)
        else:
            run = await run_in_threadpool(lab.active_for, session)
        if not run and not preset_request:
            response = await call_next(request)
            if export_queue.enabled():
                await export_request(request, response, session)
                response.set_cookie('research_session', session, httponly=True, samesite='strict',
                                    secure=request.url.scheme == 'https', path='/')
            return response
        from research.inputs import capture
        visitor_input = await capture(request)
        policy = await run_in_threadpool(lab.policy, run, session) if run else {}
        start = time.monotonic()
        if explicit_entry:
            response = RedirectResponse(f'/decoy/{run}/index', status_code=307)
        else:
            response = await call_next(request)
            if getattr(request.state, "employee_activity", None):
                return response
        route = request.scope.get('route')
        what = dict(kind='web.request', method=request.method, status=response.status_code,
                    resource=getattr(route, 'path', 'unmatched'),
                    query_keys=[k for k in request.query_params.keys() if re.fullmatch('[A-Za-z0-9_-]{1,32}', k)][:20],
                    auth_present=bool(request.headers.get('authorization')), path_hash=hashlib.sha256(path.encode()).hexdigest(),
                    probe=next((p for p in sorted(PROBES) if p in path.split('/')), None),
                    input=visitor_input, duration_ms=round((time.monotonic()-start)*1000),
                    policy_revision=policy.get('revision', 0))
        await run_in_threadpool(observe_http, 'web', session, request)
        peer = request.client.host if request.client else 'unknown'
        agent = request.headers.get('user-agent', '')[:256]
        recorded = run and await run_in_threadpool(lab.observe, run, session, peer, agent, what)
        if not recorded:
            await export_request(request, response, session)
        if preset_request and response.status_code == 200:
            try:
                world = (await run_in_threadpool(engine_provider)).world
                offer = await run_in_threadpool(
                    presets.observe_web, lab, world, session, run, path, started_ms,
                    generate=bool(recorded) and async_adaptation() and
                    os.environ.get("RESEARCH_ADAPTIVE_ENABLED", "1") == "1",
                )
                if offer:
                    response.headers["Link"] = f'<{offer}>; rel="related"'
                    response.headers["Cache-Control"] = "private, no-store"
            except (OSError, KeyError, sqlite3.Error, ValueError):
                pass  # Preset storage is optional for the original visitor response.
        if recorded and not preset_request:
            if path not in ('/', '/ui') and allow_model and os.environ.get('RESEARCH_ADAPTIVE_ENABLED', '1') == '1':
                from research.controller import adapt
                from research.model import Model

                try:
                    model = Model()
                except ValueError:
                    model = None
                if model:
                    await run_in_threadpool(adapt, lab, run, session, model)
            documents = path == '/api/documents' and request.method == 'GET' and response.status_code == 200
            business_read = (automatic_enabled() and path in ('/api/databases', '/api/assets', '/api/tickets')
                             and request.method == 'GET' and response.status_code == 200)
            if ((documents or business_read) and not allow_model and async_adaptation()
                    and os.environ.get('RESEARCH_ADAPTIVE_ENABLED', '1') == '1'):
                plan = await run_in_threadpool(lab.plan, run)
                if plan.get('origin') == 'ai':
                    await run_in_threadpool(enqueue, lab, run, session)
            if documents:
                latest = await run_in_threadpool(lab.policy, run, session)
                scene = latest.get('scene')
                if scene:
                    titles = {node['id']: node['title'] for node in scene['nodes']}
                    lead = next((node for node in latest.get('expected_next_nodes', []) if node in titles), None)
                    if lead:
                        offered = dict(kind='research.lead', resource='/api/documents', title=titles[lead],
                                       offered_nodes=[lead], policy_revision=latest['revision'])
                        if await run_in_threadpool(lab.observe, run, session, peer, agent, offered):
                            response.headers['Link'] = f'</decoy/{run}/scene/{lead}>; rel="related"'
                            response.headers['Cache-Control'] = 'private, no-store'
        response.set_cookie('research_session', session, httponly=True, samesite='strict',
                            secure=request.url.scheme == 'https', path='/')
        return response
