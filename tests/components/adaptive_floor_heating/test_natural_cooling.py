"""Verify passive evidence, persistence and option boundaries; related: natural_cooling.py, curve_storage.py."""
from copy import deepcopy
from datetime import datetime, timezone, timedelta
from pathlib import Path
from types import SimpleNamespace
from contextlib import closing
from unittest.mock import AsyncMock
import asyncio
import sqlite3
import threading
import tempfile
import unittest

from custom_components.adaptive_floor_heating.natural_cooling import NaturalCooling, valid_record
from custom_components.adaptive_floor_heating.controller import Settings
from custom_components.adaptive_floor_heating.curve_storage import CurveStore
from custom_components.adaptive_floor_heating.storage import decode_state, RuntimeStore

ZONE = timezone(timedelta(hours=9))
AT = datetime(2026,12,28,16,tzinfo=ZONE).timestamp()


def observer(at=AT, outdoor=0):
    obs=NaturalCooling()
    obs.transition(False, at-3900)
    for i in range(14):
        tick=at-3900+i*300
        obs.observe(tick,23-i*.02,outdoor,tick,tick if outdoor is not None else None,False)
    return obs


def freeze(obs, at=AT, hour=15, cycle_id="natural-1", **kwargs):
    args=dict(cycle_id=cycle_id,at=at,zone=ZONE,start_hour=hour,mode="auto",preset="home",
              start_reason="THRESHOLD_START",target=23,timeout=900)
    args.update(kwargs)
    return obs.freeze(**args)


def record():
    return freeze(observer())


class NaturalCoolingTests(unittest.TestCase):
    def test_complete_hour_and_duplicate_confirmation(self):
        obs=observer();row=freeze(obs)
        self.assertTrue(valid_record(row))
        self.assertEqual(row["status"],"complete")
        self.assertEqual(len(row["points"]),13)
        self.assertAlmostEqual(row["drop"],.24)
        self.assertEqual(row["outdoor_mean"],0)
        self.assertFalse(row["prediction_applied"])
        obs.transition(True,AT)
        self.assertIsNone(freeze(obs))
        self.assertEqual(len(obs.pending),1)

    def test_start_hour_local_date_and_modes(self):
        for hour in (12,15,18):
            at=datetime(2026,12,28,hour+1,tzinfo=ZONE).timestamp()
            self.assertEqual(freeze(observer(at),at,hour)["status"],"complete")
            early=at-1
            self.assertIsNone(freeze(observer(early),early,hour))
        for hour in (0,11,14):
            at=datetime(2026,12,29,hour,tzinfo=ZONE).timestamp()
            self.assertIsNone(freeze(observer(at),at))
        self.assertIsNone(freeze(observer(),start_reason="UNKNOWN"))
        self.assertIsNone(freeze(observer(),mode="off"))
        self.assertEqual(freeze(observer(),mode="heat")["status"],"complete")

    def test_gaps_stale_reports_and_rebound_are_explicit(self):
        obs=observer();obs.points[-1]["temperature"]=24
        row=freeze(obs)
        self.assertEqual(row["status"],"complete")
        self.assertIn("TEMPERATURE_REBOUND",row["reasons"])
        row=freeze(observer(outdoor=None))
        self.assertIn("OUTDOOR_UNAVAILABLE",row["reasons"])
        self.assertEqual(row["status"],"complete")
        obs=observer()
        for point in obs.points:point["report_at"]=AT-10000
        self.assertIsNone(freeze(obs))
        obs=observer();obs.observe(AT+700,22,0,AT+700,AT+700,False)
        row=freeze(obs,AT+700)
        self.assertIsNone(row)
        obs=observer();obs.transition(None,AT-1)
        self.assertIsNone(freeze(obs))

    # Even a short overlap requires a new full clean hour. Related: runtime.py _natural_cooling_overlap.
    def test_post_heat_overlap_clears_window_and_requires_full_clean_hour(self):
        obs=observer()
        obs.observe(AT,22.7,0,AT,AT,False,post_heat=True)
        self.assertIsNone(freeze(obs))
        self.assertEqual(obs.points,[])
        for i in range(13):
            at=AT+300+i*300
            obs.observe(at,22.7-i*.01,0,at,at,False)
            if i<12:self.assertIsNone(freeze(obs,at,cycle_id=f"early-{i}"))
        self.assertEqual(freeze(obs,AT+3900)["status"],"complete")
        self.assertEqual(len(obs.pending),1)

    def test_missing_grid_point_is_not_saved_but_legacy_incomplete_is_readable(self):
        obs=observer()
        obs.points[6]["temperature"]=None
        self.assertIsNone(freeze(obs))
        legacy=record()
        legacy.update(status="incomplete",reasons=["BEFORE_COLLECTION_START"])
        self.assertTrue(valid_record(legacy))
        self.assertEqual(NaturalCooling({"pending":[legacy]},restart=True).pending,[legacy])

    def test_short_heating_pulse_cannot_reuse_pre_on_samples(self):
        obs=observer()
        obs.transition(True,AT)
        self.assertEqual(obs.points,[])
        self.assertIsNone(obs.off_since)
        obs.transition(False,AT+10)
        obs.observe(AT+10,None,None,None,None,False,post_heat=True)
        self.assertIsNone(obs.off_since)
        self.assertIsNone(freeze(obs,AT+3610))

    def test_optional_restore_and_restart_continuity(self):
        obs=observer();freeze(obs)
        restored=NaturalCooling(obs.snapshot())
        self.assertEqual(restored.snapshot(),obs.snapshot())
        restarted=NaturalCooling(obs.snapshot(),restart=True)
        self.assertEqual(restarted.pending,obs.pending)
        self.assertEqual(restarted.points,[])
        self.assertIsNone(restarted.off_since)
        restored.observe(AT+600,22,0,AT+600,AT+600,False)
        self.assertEqual(len(restored.points),1)
        self.assertEqual(len(restored.pending),1)
        state=dict(schema_version=1,mode="auto",target=23,faults=[],natural_cooling=obs.snapshot())
        self.assertEqual(decode_state(state)["natural_cooling"]["pending"],obs.pending)
        state["natural_cooling"]["pending"][0]["points"]="broken"
        decoded=decode_state(state)
        self.assertEqual(decoded["natural_cooling"]["pending"],[])
        self.assertEqual((decoded["mode"],decoded["target"]),("auto",23))
        self.assertEqual(NaturalCooling({"points":[None],"pending":[None]}).snapshot()["points"],[])

    def test_option_defaults_and_validation(self):
        self.assertEqual(Settings.from_options({}).natural_cooling_start_hour,15)
        for hour in (12,15,18):
            self.assertEqual(Settings.from_options({"natural_cooling_start_hour":hour}).natural_cooling_start_hour,hour)
        for value in (11,19,15.5,True,"15",None,float("nan")):
            with self.assertRaises(ValueError):Settings.from_options({"natural_cooling_start_hour":value})

    # A corrupt optional number must not reset otherwise valid AUTO intent. Related: storage.py.
    def test_huge_optional_numbers_preserve_valid_intent(self):
        huge=10**1000
        for number in (huge,-huge,float("inf"),float("nan")):
            for field in ("off_since","last_transition"):
                state=dict(schema_version=1,mode="auto",target=24,faults=[],natural_cooling={field:number})
                restored=decode_state(state)
                self.assertEqual((restored["mode"],restored["target"]),("auto",24))
                self.assertIsNone(restored["natural_cooling"][field])
        state=observer().snapshot()
        state["points"][0]["temperature"]=huge
        state["pending"]=[dict(record(),confirmed_at=huge)]
        restored=decode_state(dict(schema_version=1,mode="auto",target=24,faults=[],natural_cooling=state))
        self.assertEqual((restored["mode"],restored["target"]),("auto",24))
        self.assertEqual(restored["natural_cooling"]["points"],[])
        self.assertEqual(restored["natural_cooling"]["pending"],[])


class NaturalCoolingStorageTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.folder=tempfile.TemporaryDirectory()
        root=Path(self.folder.name)
        self.hass=SimpleNamespace(config=SimpleNamespace(path=lambda *parts:str(root.joinpath(*parts))))
        self.store=CurveStore(self.hass,"natural-test")
        await self.store.open()

    async def asyncTearDown(self):
        self.folder.cleanup()

    async def test_durable_idempotent_snapshot_and_no_learning(self):
        row=record()
        baseline=deepcopy(self.store.model.memory["COOLING"].dump())
        await self.store.save_natural_cooling(row)
        await self.store.save_natural_cooling(row)
        first=await self.store.read_natural_cooling(limit=1)
        await self.store.save_natural_cooling(dict(row,cycle_id="natural-2",confirmed_at=AT+1,started_at=AT-3599,
            points=[dict(p,at=p["at"]+1) for p in row["points"]]))
        self.assertEqual((await self.store.read_natural_cooling(snapshot=first["snapshot"]))["records"],[row])
        reopened=CurveStore(self.hass,"natural-test");await reopened.open()
        self.assertEqual((await reopened.read_natural_cooling())["total"],2)
        self.assertEqual(self.store.model.memory["COOLING"].dump(),baseline)
        for kwargs in ({"limit":101},{"offset":-1},{"snapshot":True}):
            with self.assertRaises(ValueError):await self.store.read_natural_cooling(**kwargs)
        with self.assertRaises(ValueError):await self.store.save_natural_cooling(dict(row,points=[]))
        await self.store.reset()
        self.assertEqual((await self.store.read_natural_cooling())["total"],0)

    async def test_retention_cleans_collection_without_model_changes(self):
        await self.store.save_natural_cooling(record())
        await self.store.cleanup(now=datetime.fromtimestamp(AT,timezone.utc)+timedelta(days=121))
        self.assertEqual((await self.store.read_natural_cooling())["total"],0)

    async def test_runtime_store_does_not_fallback_off_for_corrupt_optional_data(self):
        store=RuntimeStore.__new__(RuntimeStore)
        store._store=SimpleNamespace(async_load=AsyncMock(return_value=dict(
            schema_version=1,mode="auto",target=24,preset="home",faults=[],
            natural_cooling=dict(off_since=10**1000))))
        restored=await store.load()
        self.assertEqual((restored["mode"],restored["target"]),("auto",24))

    # A concurrent writer may reset between SELECT statements; one SQL snapshot must survive.
    # Related: curve_storage.py _read_natural_cooling.
    async def test_read_snapshot_stays_consistent_with_external_delete(self):
        row=record();await self.store.save_natural_cooling(row)
        original=self.store._connect
        deleted=[]
        def connect():
            conn=original()
            def trace(sql):
                if sql.startswith("SELECT payload FROM natural_cooling") and not deleted:
                    with closing(sqlite3.connect(self.store.path)) as writer, writer:
                        writer.execute("DELETE FROM natural_cooling")
                    deleted.append(True)
            conn.set_trace_callback(trace)
            return conn
        self.store._connect=connect
        result=await self.store.read_natural_cooling()
        self.assertEqual(deleted,[True])
        self.assertEqual(result["total"],1)
        self.assertEqual(result["records"],[row])
        self.store._connect=original
        self.assertEqual((await self.store.read_natural_cooling())["total"],0)

    async def test_read_serializes_with_learning_reset(self):
        row=record();await self.store.save_natural_cooling(row)
        entered=threading.Event();release=threading.Event()
        original=self.store._read_natural_cooling
        def paused(*args):
            entered.set()
            if not release.wait(5):raise TimeoutError("test reader was not released")
            return original(*args)
        self.store._read_natural_cooling=paused
        read=asyncio.create_task(self.store.read_natural_cooling())
        reset=None
        try:
            self.assertTrue(await asyncio.wait_for(asyncio.to_thread(entered.wait,3),4))
            reset=asyncio.create_task(self.store.reset())
            await asyncio.sleep(0)
            self.assertFalse(reset.done())
            release.set()
            result=await read
            self.assertEqual((result["total"],result["records"]),(1,[row]))
            await reset
            self.store._read_natural_cooling=original
            self.assertEqual((await self.store.read_natural_cooling())["total"],0)
        finally:
            release.set()
            await asyncio.gather(read,*([reset] if reset else []),return_exceptions=True)
