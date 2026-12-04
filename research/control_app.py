"""Loopback model and research control listener for isolated deployments."""

import asyncio
import logging
import os
import sqlite3
from contextlib import asynccontextmanager

from fastapi import FastAPI

from audit.situations import publish_reports
from business.storage import restore
from dws.world import World
from replay.engine import Engine
from research.api import current_lab, install_routes
from research.template_scenes import consume as consume_template_scenes
from research.worker import automatic_enabled, consume, enabled
from research import split_adaptation, split_monitoring, split_sync, split_world


def checkpoint():
    engine = Engine(World({"meta": {"seed": "checkpoint-loader"}}))
    state = restore(engine)
    if state is None:
        raise RuntimeError("Business DWS checkpoint is unavailable")
    return engine, state


async def monitor_releases(stop, interval=5):
    prior_failure = None
    while not stop.is_set():
        try:
            lab = current_lab()
            result = await asyncio.to_thread(lab.compensate_unready, inspect_only=True)
            failure = (result["active_run"], tuple(result["failed"])) if result["status"] == "unready" else None
            if failure is not None and failure == prior_failure:
                await asyncio.to_thread(lab.compensate_unready)
                failure = None
            prior_failure = failure
        except Exception as exc:
            prior_failure = None
            logging.getLogger(__name__).warning("Release health probe failed (%s)", type(exc).__name__)
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval)
        except TimeoutError:
            pass


async def bootstrap_scene(stop, interval=30):
    """Prepare the shared HTTP scene used by the existing session worker."""
    from research.model import Model

    run = None
    while not stop.is_set():
        try:
            lab = current_lab()
            if await asyncio.to_thread(lab.active):
                return
            if run is None:
                run = await asyncio.to_thread(lab.pending_automatic_run)
                if run is None:
                    engine, _ = await asyncio.to_thread(checkpoint)
                    result = await asyncio.to_thread(lab.create, engine.world, "plain", Model(),
                                                     automatic=True)
                    run = result["run_id"]
            await asyncio.to_thread(lab.activate, run, only_if_inactive=True)
            return
        except Exception as exc:
            logging.getLogger(__name__).warning("Automatic scene initialization pending (%s)", type(exc).__name__)
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval)
        except TimeoutError:
            pass


async def monitor_situations(stop, interval=15):
    while not stop.is_set():
        try:
            publish = split_monitoring.publish_situation if split_sync.enabled() else publish_reports
            await asyncio.to_thread(publish)
            if os.environ.get("HONEYNET_SITUATION_MODEL") == "1":
                from audit.situation_model import assess_next

                await asyncio.to_thread(assess_next)
        except Exception as exc:
            logging.getLogger(__name__).warning("Situation report collection failed (%s)", type(exc).__name__)
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval)
        except TimeoutError:
            pass


async def split_maintenance(stop):
    lab = current_lab()
    await asyncio.to_thread(split_sync.initialize, lab)
    while not stop.is_set():
        for action in (split_sync.resume, split_sync.pull_events, split_world.push, split_adaptation.advance,
                       split_monitoring.refresh, split_sync.clean_runtimes):
            try:
                await asyncio.to_thread(action, lab)
            except ValueError as exc:
                logging.getLogger(__name__).warning("Decoy %s will retry (%s)", action.__name__, exc)
            except (OSError, sqlite3.Error) as exc:
                logging.getLogger(__name__).warning("Decoy %s will retry (%s)", action.__name__, type(exc).__name__)
        try:
            await asyncio.wait_for(stop.wait(), timeout=2)
        except TimeoutError:
            pass


async def write_publications(stop):
    from business.app import _apply_publication, get_engine

    await asyncio.to_thread(get_engine)
    while not stop.is_set():
        try:
            await asyncio.to_thread(_apply_publication)
        except (OSError, ValueError, sqlite3.Error) as exc:
            logging.getLogger(__name__).warning("OPS publication worker will retry (%s)", type(exc).__name__)
        try:
            await asyncio.wait_for(stop.wait(), timeout=1)
        except TimeoutError:
            pass


@asynccontextmanager
async def lifespan(_app):
    stop = asyncio.Event()
    tasks = [asyncio.create_task(consume_template_scenes(current_lab, lambda: checkpoint()[0].world, stop))]
    if os.environ.get("HONEYNET_DWS_WRITER") == "1":
        tasks.append(asyncio.create_task(write_publications(stop)))
    if split_sync.enabled():
        tasks.append(asyncio.create_task(split_maintenance(stop)))
    if os.environ.get("HONEYNET_EXTERNAL_STATE_FILE"):
        from research.external_decoys import consume as consume_external

        tasks.append(asyncio.create_task(consume_external(lambda: checkpoint()[0].world, stop)))
    if automatic_enabled():
        tasks.append(asyncio.create_task(bootstrap_scene(stop)))
    if enabled():
        tasks.append(asyncio.create_task(consume(current_lab, stop)))
    if (os.environ.get("HONEYNET_RELEASE_MONITOR") == "1"
            or os.environ.get("RESEARCH_AUTO_SERVICE_CAPABILITIES")):
        tasks.append(asyncio.create_task(monitor_releases(stop)))
    if os.environ.get("HONEYNET_SITUATION_REPORTS") == "1":
        tasks.append(asyncio.create_task(monitor_situations(stop)))
    try:
        yield
    finally:
        stop.set()
        await asyncio.gather(*tasks)


app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
install_routes(app, lambda: checkpoint()[0], lambda: checkpoint()[1]["events"], surface="control")
