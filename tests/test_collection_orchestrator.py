import tempfile
from pathlib import Path
from threading import Event
from unittest import TestCase
from unittest.mock import patch

from bosshunter.collection.base import CollectorHooks
from bosshunter.collection.models import JobCandidate, PlatformCollectionResult
from bosshunter.collection.orchestrator import (
    CollectionOrchestrator,
    normalize_collection_options,
    validate_collection_options,
)
from bosshunter.collection.registry import CollectorRegistry
from bosshunter.db import get_db, insert_job


def _candidate(platform: str, source_id: str, title: str = "正常岗位") -> JobCandidate:
    return JobCandidate(
        platform=platform,
        source_job_id=source_id,
        title=title,
        company="示例公司",
        city="北京",
        city_code="530" if platform == "zhilian" else "101010100",
        jd="负责岗位相关工作",
        url=f"https://example.test/{platform}/{source_id}",
    )


def _options(*, order=None, auto_score=False):
    order = order or ["boss"]
    values = {}
    for platform in order:
        values[platform] = {
            "keywords": ["AI"],
            "cities": ["北京"],
            "city_codes": {"北京": "530"} if platform == "zhilian" else {"北京": "101010100"},
            "max_pages": 1,
            "sort": "default",
        }
    return {"platform_order": order, "auto_score": auto_score, "platforms": values}


class _FakeCollector:
    def __init__(self, platform, events, candidates, *, stop=False):
        self.platform = platform
        self.events = events
        self.candidates = candidates
        self.stop = stop

    def collect(self, _request, hooks: CollectorHooks):
        self.events.append(f"start:{self.platform}")
        for candidate in self.candidates:
            if hooks.stop_event and hooks.stop_event.is_set():
                return PlatformCollectionResult(self.platform, "stopped", "user_stopped", "用户已停止")
            if not hooks.on_list_candidate(candidate):
                continue
            if not hooks.on_candidate(candidate):
                self.events.append(f"target:{self.platform}")
                return PlatformCollectionResult(self.platform, "completed", "target_reached", "达到目标")
            if self.stop:
                hooks.stop_event.set()
                return PlatformCollectionResult(self.platform, "stopped", "user_stopped", "用户已停止")
        return PlatformCollectionResult(self.platform, "completed", "search_exhausted", "无更多结果")


class _BlockedCollector:
    def __init__(self, platform, events, reason_code):
        self.platform = platform
        self.events = events
        self.reason_code = reason_code

    def collect(self, _request, _hooks: CollectorHooks):
        self.events.append(f"start:{self.platform}")
        return PlatformCollectionResult(self.platform, "blocked", self.reason_code, "平台已阻断")


class CollectionOrchestratorTests(TestCase):
    def test_collection_failures_preserve_context_and_remain_bounded(self):
        from bosshunter.collection_run_store import get_collection_run

        class FailureCollector:
            def collect(self, request, hooks):
                hooks.on_event(city="深圳", keyword="AI", page=2)
                for i in range(201):
                    hooks.on_parse_failed(f"详情缺少字段 {i}")
                candidate = _candidate("boss", "save-error", "保存失败测试岗位")
                if hooks.on_list_candidate(candidate):
                    hooks.on_candidate(candidate)
                return PlatformCollectionResult("boss", "completed_with_shortage", "incomplete", "部分岗位处理失败")

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "errors.db"
            with patch("bosshunter.collection.orchestrator.insert_job_if_new", side_effect=RuntimeError("private data")):
                result = CollectionOrchestrator({}, db_path=path, registry=CollectorRegistry({"boss": FailureCollector})).run(_options())
            state = get_collection_run(path, result["run_id"])["platform_states"]["boss"]
            self.assertEqual(state["parse_failed"], 201)
            self.assertEqual(state["save_failed"], 1)
            records = state["error_records"]
            self.assertEqual(len(records), 200)
            self.assertEqual(records[0]["reason"], "详情缺少字段 2")
            self.assertEqual(records[0]["kind"], "parse")
            self.assertEqual(records[0]["city"], "深圳")
            self.assertEqual(records[0]["keyword"], "AI")
            self.assertEqual(records[0]["page"], 2)
            self.assertEqual(records[0]["title"], "")
            self.assertEqual(records[-1]["kind"], "save")
            self.assertEqual(records[-1]["title"], "保存失败测试岗位")
            self.assertEqual(records[-1]["reason"], "保存岗位失败：RuntimeError")
            self.assertNotIn("private data", str(records))
            self.assertEqual(result["collected_job_ids"], [])

    def test_filter_records_are_bounded_persisted_and_separate_from_jobs(self):
        from bosshunter.collection_run_store import get_collection_run

        candidates = [_candidate("boss", str(i), "外包岗位") for i in range(205)]
        registry = CollectorRegistry({"boss": lambda: _FakeCollector("boss", [], candidates)})
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "collection.db"
            result = CollectionOrchestrator(
                {"profile": {"deal_breakers": ["外包"]}}, db_path=db_path, registry=registry,
            ).run(_options())
            saved = get_collection_run(db_path, result["run_id"])
            state = saved["platform_states"]["boss"]
            self.assertEqual(state["filtered"], 205)
            self.assertEqual(len(state["filter_records"]), 200)
            self.assertEqual(state["filter_records"][0]["source_job_id"], "5")
            self.assertEqual(state["filter_records"][-1]["source_job_id"], "204")
            self.assertIn("外包", state["filter_records"][0]["reason"])
            self.assertEqual(state["filter_records"][0]["company"], "示例公司")
            conn = get_db(db_path)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], 0)
            conn.close()

    def test_filter_records_preserve_platform_event_company_and_jd_reasons(self):
        class FilterCollector:
            def collect(self, request, hooks):
                candidate = _candidate(request.platform, "salary")
                hooks.on_event(message="薪资低于硬性要求: 10K < 12K", increment_filtered=True,
                               filtered_candidate=candidate)
                blocked = _candidate(request.platform, "blocked")
                blocked.company = "屏蔽公司"
                hooks.on_list_candidate(blocked)
                jd = _candidate(request.platform, "jd")
                jd.jd = "要求驻场"
                if hooks.on_list_candidate(jd):
                    hooks.on_candidate(jd)
                return PlatformCollectionResult(request.platform, "completed", "search_exhausted", "无更多结果")

        registry = CollectorRegistry({p: FilterCollector for p in ("boss", "zhilian")})
        with tempfile.TemporaryDirectory() as tmp:
            result = CollectionOrchestrator(
                {"profile": {"blocked_companies": ["屏蔽公司"], "jd_deal_breakers": ["驻场"]}},
                db_path=Path(tmp) / "collection.db", registry=registry,
            ).run(_options(order=["boss", "zhilian"]))
        for state in result["platforms"].values():
            self.assertEqual(state["filtered"], 3)
            self.assertEqual([r["source_job_id"] for r in state["filter_records"]], ["salary", "blocked", "jd"])
            self.assertIn("10K < 12K", state["filter_records"][0]["reason"])
            self.assertIn("屏蔽公司", state["filter_records"][1]["reason"])
            self.assertIn("驻场", state["filter_records"][2]["reason"])

    def test_boss_zero_new_reports_duplicate_and_filtered_counts(self):
        candidates = [_candidate("boss", "duplicate"), _candidate("boss", "filtered", "外包岗位")]
        registry = CollectorRegistry({"boss": lambda: _FakeCollector("boss", [], candidates)})
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "collection.db"
            conn = get_db(db_path)
            insert_job(conn, candidates[0].as_job_record())
            conn.close()
            result = CollectionOrchestrator(
                {"profile": {"deal_breakers": ["外包"]}}, db_path=db_path, registry=registry,
            ).run(_options())
        state = result["platforms"]["boss"]
        self.assertEqual(result["status"], "completed_with_shortage")
        self.assertEqual(state["reason_code"], "no_new_jobs")
        for text in ("新增 0 条", "读取 2 条", "重复 1 条", "过滤 1 条"):
            self.assertIn(text, state["message"])
        self.assertEqual(result["collected_job_ids"], [])

    def test_boss_summary_preserves_empty_search_reason(self):
        collector = _BlockedCollector("boss", [], "no_jobs_extracted")
        collector.collect = lambda *_: PlatformCollectionResult(
            "boss", "completed_with_shortage", "no_jobs_extracted", "BOSS 本轮未读取到岗位",
        )
        registry = CollectorRegistry({"boss": lambda: collector})
        with tempfile.TemporaryDirectory() as tmp:
            result = CollectionOrchestrator(
                {}, db_path=Path(tmp) / "collection.db", registry=registry,
            ).run(_options())
        state = result["platforms"]["boss"]
        self.assertEqual(state["reason_code"], "no_jobs_extracted")
        self.assertIn("本轮未读取到岗位", state["message"])
        self.assertIn("新增 0 条", state["message"])

    def test_two_platforms_are_strictly_serial_and_save_only_new_rows(self):
        events = []
        boss_candidates = [
            _candidate("boss", "duplicate"),
            _candidate("boss", "filtered", "包含黑名单词岗位"),
            _candidate("boss", "save-fail"),
            _candidate("boss", "boss-new-1"),
            _candidate("boss", "boss-new-2"),
        ]
        zhilian_candidates = [_candidate("zhilian", "zl-new-1"), _candidate("zhilian", "zl-new-2")]
        registry = CollectorRegistry({
            "boss": lambda: _FakeCollector("boss", events, boss_candidates),
            "zhilian": lambda: _FakeCollector("zhilian", events, zhilian_candidates),
        })
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "collection.db"
            db = get_db(db_path)
            try:
                insert_job(db, {**_candidate("boss", "duplicate").as_job_record()})
            finally:
                db.close()
            config = {"profile": {"deal_breakers": ["黑名单词"]}}
            real_insert = __import__("bosshunter.db", fromlist=["insert_job_if_new"]).insert_job_if_new

            def insert(record_conn, record, **kwargs):
                if record.get("source_job_id") == "save-fail":
                    raise RuntimeError("fixture save failure")
                return real_insert(record_conn, record, **kwargs)

            with patch("bosshunter.collection.orchestrator.insert_job_if_new", side_effect=insert):
                result = CollectionOrchestrator(config, db_path=db_path, registry=registry).run(
                    _options(order=["boss", "zhilian"])
                )

            db = get_db(db_path)
            try:
                rows = db.execute("SELECT id, source_platform FROM jobs ORDER BY id").fetchall()
            finally:
                db.close()

        self.assertEqual(events, ["start:boss", "start:zhilian"])
        self.assertEqual(result["platforms"]["boss"]["new"], 2)
        self.assertEqual(result["platforms"]["boss"]["duplicate"], 1)
        self.assertEqual(result["platforms"]["boss"]["filtered"], 1)
        self.assertEqual(result["platforms"]["boss"]["save_failed"], 1)
        self.assertEqual(result["platforms"]["zhilian"]["new"], 2)
        self.assertEqual(result["collected_job_ids"], ["boss-new-1", "boss-new-2", "zhilian:zl-new-1", "zhilian:zl-new-2"])
        self.assertEqual({row["source_platform"] for row in rows}, {"boss", "zhilian"})

    def test_auto_score_is_opt_in_and_receives_only_this_run_ids(self):
        candidates = [_candidate("boss", "new-1")]
        registry = CollectorRegistry({"boss": lambda: _FakeCollector("boss", [], candidates)})
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "collection.db"
            with patch("bosshunter.ai.scorer.score_jobs") as score_jobs:
                result = CollectionOrchestrator({}, db_path=db_path, registry=registry).run(
                    _options(auto_score=True)
                )
        score_jobs.assert_called_once()
        kwargs = score_jobs.call_args.kwargs
        self.assertEqual(kwargs["scope"], "selected")
        self.assertEqual(kwargs["job_ids"], ["new-1"])
        self.assertFalse(kwargs["force_rescore"])
        self.assertEqual(result["collected_job_ids"], ["new-1"])

        with tempfile.TemporaryDirectory() as tmp:
            with patch("bosshunter.ai.scorer.score_jobs") as score_jobs:
                CollectionOrchestrator({}, db_path=Path(tmp) / "collection.db", registry=registry).run(
                    _options(auto_score=False)
                )
        score_jobs.assert_not_called()

    def test_stop_event_does_not_start_the_next_platform_or_scoring(self):
        events = []
        stop_event = Event()
        registry = CollectorRegistry({
            "boss": lambda: _FakeCollector("boss", events, [_candidate("boss", "one")], stop=True),
            "zhilian": lambda: _FakeCollector("zhilian", events, [_candidate("zhilian", "two")]),
        })
        with tempfile.TemporaryDirectory() as tmp:
            config = {"_workbench_stop_event": stop_event}
            with patch("bosshunter.ai.scorer.score_jobs") as score_jobs:
                result = CollectionOrchestrator(config, db_path=Path(tmp) / "collection.db", registry=registry).run(
                    _options(order=["boss", "zhilian"], auto_score=True)
                )
        self.assertEqual(events, ["start:boss"])
        self.assertEqual(result["status"], "stopped")
        self.assertNotIn("start:zhilian", events)
        score_jobs.assert_not_called()

    def test_login_required_stops_only_current_platform_and_continues_queue(self):
        events = []
        registry = CollectorRegistry({
            "zhilian": lambda: _BlockedCollector("zhilian", events, "login_required"),
            "boss": lambda: _FakeCollector("boss", events, [_candidate("boss", "boss-after-login")]),
        })
        with tempfile.TemporaryDirectory() as tmp:
            result = CollectionOrchestrator(
                {}, db_path=Path(tmp) / "collection.db", registry=registry
            ).run(_options(order=["zhilian", "boss"]))

        self.assertEqual(events, ["start:zhilian", "start:boss"])
        self.assertEqual(result["status"], "completed_with_errors")
        self.assertEqual(result["platforms"]["zhilian"]["reason_code"], "login_required")
        self.assertEqual(result["platforms"]["boss"]["new"], 1)

    def test_platform_local_block_does_not_cancel_queued_platforms(self):
        # Regression: a BOSS captcha left 猎聘 stuck at "queued" forever, so a
        # 2-hour run produced zero liepin jobs. A platform-local block must only
        # end that platform; the rest of the queue still runs.
        events = []
        registry = CollectorRegistry({
            "zhilian": lambda: _BlockedCollector("zhilian", events, "rate_limit"),
            "boss": lambda: _FakeCollector("boss", events, [_candidate("boss", "started-anyway")]),
        })
        with tempfile.TemporaryDirectory() as tmp:
            result = CollectionOrchestrator(
                {}, db_path=Path(tmp) / "collection.db", registry=registry
            ).run(_options(order=["zhilian", "boss"]))

        self.assertEqual(events, ["start:zhilian", "start:boss"])
        self.assertEqual(result["status"], "completed_with_errors")
        self.assertEqual(result["platforms"]["zhilian"]["reason_code"], "rate_limit")
        self.assertEqual(result["platforms"]["boss"]["status"], "completed")
        self.assertEqual(result["platforms"]["boss"]["new"], 1)

    def test_legacy_search_values_override_empty_platform_defaults(self):
        result = normalize_collection_options({
            "search": {"keywords": ["后端"], "cities": ["上海"]},
            "platforms": {"boss": {"search": {"keywords": [], "cities": []}}},
            "profile": {"target_cities": ["北京"]},
        })
        self.assertEqual(result["platforms"]["boss"]["keywords"], ["后端"])
        self.assertEqual(result["platforms"]["boss"]["cities"], ["上海"])

    def test_boss_filters_survive_normalization_and_invalid_values_are_removed(self):
        result = normalize_collection_options({
            "search": {
                "keywords": ["后端"],
                "cities": ["北京"],
                "filters": {
                    "job_type": ["全职"],
                    "experience": ["1-3年", "任意经验"],
                    "industry": ["100001", "bad&sortType=2"],
                },
            },
        })

        self.assertEqual(result["platforms"]["boss"]["filters"], {
            "job_type": ["全职"],
            "experience": ["1-3年"],
            "industry": ["100001"],
        })

    def test_zhilian_city_code_is_resolved_from_city_name(self):
        result = normalize_collection_options({}, {
            "platform_order": ["zhilian"],
            "auto_score": False,
            "platforms": {
                "zhilian": {
                    "keywords": ["AI"],
                    "cities": ["北京市"],
                    "max_pages": 1,
                    "sort": "default",
                },
            },
        })
        self.assertEqual(result["platforms"]["zhilian"]["city_codes"], {"北京市": "530"})

        legacy_boss_code = normalize_collection_options({}, {
            "platform_order": ["zhilian"],
            "auto_score": False,
            "platforms": {
                "zhilian": {
                    "keywords": ["AI"],
                    "cities": ["北京"],
                    "city_codes": {"北京": "101010100"},
                    "max_pages": 1,
                    "sort": "default",
                },
            },
        })
        self.assertEqual(legacy_boss_code["platforms"]["zhilian"]["city_codes"], {"北京": "530"})

    def test_disabled_zhilian_is_not_in_implicit_default_queue(self):
        result = normalize_collection_options({
            "search": {"keywords": ["后端"], "cities": ["北京"]},
            "collection": {"default_order": ["boss", "zhilian"]},
            "platforms": {"zhilian": {"enabled": False, "search": {}}},
        })
        self.assertEqual(result["platform_order"], ["boss"])


class ValidateCollectionOptionsTests(TestCase):
    """validate_collection_options 错误路径覆盖。"""

    def test_rejects_empty_platform_order(self):
        with self.assertRaises(ValueError, msg="至少选择一个采集平台"):
            normalize_collection_options({}, {"platform_order": [], "platforms": {}})

    def test_rejects_duplicate_platforms(self):
        with self.assertRaises(ValueError, msg="不能重复"):
            normalize_collection_options({}, {
                "platform_order": ["boss", "boss"],
                "platforms": {"boss": {"keywords": ["AI"], "cities": ["北京"]}},
            })

    def test_rejects_unsupported_platform(self):
        with self.assertRaises(ValueError, msg="只支持"):
            normalize_collection_options({}, {
                "platform_order": ["unknown"],
                "platforms": {"unknown": {"keywords": ["AI"], "cities": ["北京"]}},
            })

    def test_rejects_missing_keywords(self):
        with self.assertRaises(ValueError, msg="关键词"):
            normalize_collection_options({}, {
                "platform_order": ["boss"],
                "platforms": {"boss": {"keywords": [], "cities": ["北京"]}},
            })

    def test_rejects_missing_cities(self):
        with self.assertRaises(ValueError, msg="城市"):
            normalize_collection_options({}, {
                "platform_order": ["zhilian"],
                "platforms": {"zhilian": {"keywords": ["AI"], "cities": []}},
            })

    def test_rejects_invalid_max_pages(self):
        with self.assertRaises(ValueError, msg="最大页数"):
            normalize_collection_options({}, {
                "platform_order": ["boss"],
                "platforms": {"boss": {"keywords": ["AI"], "cities": ["北京"], "max_pages": 0}},
            })

    def test_rejects_max_pages_over_10(self):
        with self.assertRaises(ValueError, msg="范围"):
            normalize_collection_options({}, {
                "platform_order": ["boss"],
                "platforms": {"boss": {"keywords": ["AI"], "cities": ["北京"], "max_pages": 11}},
            })

    def test_rejects_invalid_sort(self):
        with self.assertRaises(ValueError, msg="排序"):
            normalize_collection_options({}, {
                "platform_order": ["boss"],
                "platforms": {"boss": {"keywords": ["AI"], "cities": ["北京"], "sort": "invalid"}},
            })

    def test_rejects_non_bool_auto_score(self):
        with self.assertRaises(ValueError, msg="auto_score"):
            validate_collection_options({
                "platform_order": ["boss"],
                "auto_score": "yes",
                "platforms": {"boss": {"keywords": ["AI"], "cities": ["北京"]}},
            })


class CityCodeResolutionTests(TestCase):
    """51job / liepin 城市编码解析。"""

    def test_51job_city_code_resolved(self):
        result = normalize_collection_options({}, {
            "platform_order": ["51job"],
            "platforms": {"51job": {"keywords": ["AI"], "cities": ["北京"], "max_pages": 1}},
        })
        self.assertEqual(result["platforms"]["51job"]["city_codes"], {"北京": "010000"})

    def test_51job_unsupported_city_raises(self):
        with self.assertRaises(ValueError, msg="尚未支持"):
            normalize_collection_options({}, {
                "platform_order": ["51job"],
                "platforms": {"51job": {"keywords": ["AI"], "cities": ["未知城市"], "max_pages": 1}},
            })

    def test_liepin_city_code_resolved(self):
        result = normalize_collection_options({}, {
            "platform_order": ["liepin"],
            "platforms": {"liepin": {"keywords": ["AI"], "cities": ["北京"], "max_pages": 1}},
        })
        self.assertEqual(result["platforms"]["liepin"]["city_codes"]["北京"], "010")

    def test_liepin_unsupported_city_raises(self):
        with self.assertRaises(ValueError, msg="尚未支持"):
            normalize_collection_options({}, {
                "platform_order": ["liepin"],
                "platforms": {"liepin": {"keywords": ["AI"], "cities": ["未知城市"], "max_pages": 1}},
            })

    def test_zhilian_unsupported_city_raises(self):
        with self.assertRaises(ValueError, msg="暂未内置"):
            normalize_collection_options({}, {
                "platform_order": ["zhilian"],
                "platforms": {"zhilian": {"keywords": ["AI"], "cities": ["未知城市"], "max_pages": 1}},
            })


class NormalizeCollectionOptionsTests(TestCase):
    """normalize_collection_options 配置合并路径。"""

    def test_config_default_order_with_enabled_platforms(self):
        result = normalize_collection_options({
            "search": {"keywords": ["后端"], "cities": ["北京"]},
            "collection": {"default_order": ["boss", "zhilian", "51job"]},
            "platforms": {
                "zhilian": {"enabled": True, "search": {"keywords": ["AI"], "cities": ["北京"]}},
                "51job": {"enabled": True, "search": {"keywords": ["AI"], "cities": ["北京"]}},
            },
        })
        self.assertEqual(result["platform_order"], ["boss", "zhilian", "51job"])

    def test_explicit_platform_order_filters_to_selected(self):
        result = normalize_collection_options({
            "search": {"keywords": ["后端"], "cities": ["北京"]},
        }, {
            "platform_order": ["boss", "zhilian"],
            "platforms": {"boss": {"keywords": ["AI"], "cities": ["北京"]}},
        })
        self.assertEqual(result["platform_order"], ["boss"])

    def test_platform_search_merges_with_config_defaults(self):
        result = normalize_collection_options({
            "platforms": {"boss": {"search": {"keywords": ["默认词"], "cities": ["北京"]}}},
        }, {
            "platform_order": ["boss"],
            "platforms": {"boss": {"keywords": ["覆盖词"]}},
        })
        self.assertEqual(result["platforms"]["boss"]["keywords"], ["覆盖词"])
        self.assertEqual(result["platforms"]["boss"]["cities"], ["北京"])

    def test_boss_defaults_to_target_cities_when_missing(self):
        result = normalize_collection_options({
            "profile": {"target_cities": ["上海", "深圳"]},
            "search": {"keywords": ["AI"]},
        })
        self.assertEqual(result["platforms"]["boss"]["cities"], ["上海", "深圳"])

    def test_non_bool_max_pages_raises(self):
        with self.assertRaises(ValueError, msg="整数"):
            normalize_collection_options({}, {
                "platform_order": ["boss"],
                "platforms": {"boss": {"keywords": ["AI"], "cities": ["北京"], "max_pages": "abc"}},
            })


class SharedProcessorTests(TestCase):
    """_SharedProcessor inspect/save 逻辑。"""

    def test_inspect_deduplicates_existing_job(self):
        events = []
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "test.db"
            db = get_db(db_path)
            insert_job(db, {**_candidate("boss", "dup").as_job_record()})
            db.close()
            registry = CollectorRegistry({"boss": lambda: _FakeCollector("boss", events, [_candidate("boss", "dup")])})
            result = CollectionOrchestrator({}, db_path=db_path, registry=registry).run(_options())
            self.assertEqual(result["platforms"]["boss"]["duplicate"], 1)
            self.assertEqual(result["platforms"]["boss"]["new"], 0)

    def test_inspect_filters_deal_breaker_in_title(self):
        events = []
        registry = CollectorRegistry({"boss": lambda: _FakeCollector("boss", events, [_candidate("boss", "x", "外包岗位")])})
        with tempfile.TemporaryDirectory() as tmp:
            result = CollectionOrchestrator(
                {"profile": {"deal_breakers": ["外包"]}},
                db_path=Path(tmp) / "test.db", registry=registry,
            ).run(_options())
        self.assertEqual(result["platforms"]["boss"]["filtered"], 1)
        self.assertEqual(result["platforms"]["boss"]["new"], 0)

    def test_inspect_filters_blocked_company(self):
        events = []
        c = _candidate("boss", "x")
        c = JobCandidate(**{**c.__dict__, "company": "黑名单公司"})
        registry = CollectorRegistry({"boss": lambda: _FakeCollector("boss", events, [c])})
        with tempfile.TemporaryDirectory() as tmp:
            result = CollectionOrchestrator(
                {"profile": {"blocked_companies": ["黑名单公司"]}},
                db_path=Path(tmp) / "test.db", registry=registry,
            ).run(_options())
        self.assertEqual(result["platforms"]["boss"]["filtered"], 1)

    def test_save_filters_jd_deal_breaker(self):
        events = []
        c = _candidate("boss", "x", "正常岗位")
        c = JobCandidate(**{**c.__dict__, "jd": "包含外包关键词的JD"})
        registry = CollectorRegistry({"boss": lambda: _FakeCollector("boss", events, [c])})
        with tempfile.TemporaryDirectory() as tmp:
            result = CollectionOrchestrator(
                {"profile": {"jd_deal_breakers": ["外包"]}},
                db_path=Path(tmp) / "test.db", registry=registry,
            ).run(_options())
        self.assertEqual(result["platforms"]["boss"]["filtered"], 1)
        self.assertEqual(result["platforms"]["boss"]["new"], 0)


class OrchestrationFlowTests(TestCase):
    """CollectionOrchestrator.run 编排流程。"""

    def test_collection_error_becomes_blocked_result(self):
        from bosshunter.collection.base import CollectionError

        class _ErrorCollector:
            platform = "boss"
            def collect(self, _req, _hooks):
                raise CollectionError("test_error", "test error")

        registry = CollectorRegistry({"boss": lambda: _ErrorCollector()})
        with tempfile.TemporaryDirectory() as tmp:
            result = CollectionOrchestrator({}, db_path=Path(tmp) / "test.db", registry=registry).run(_options())
        self.assertEqual(result["platforms"]["boss"]["status"], "blocked")
        self.assertEqual(result["platforms"]["boss"]["reason_code"], "test_error")

    def test_generic_exception_becomes_failed_result(self):
        class _CrashCollector:
            platform = "boss"
            def collect(self, _req, _hooks):
                raise RuntimeError("unexpected crash")

        registry = CollectorRegistry({"boss": lambda: _CrashCollector()})
        with tempfile.TemporaryDirectory() as tmp:
            result = CollectionOrchestrator({}, db_path=Path(tmp) / "test.db", registry=registry).run(_options())
        self.assertEqual(result["platforms"]["boss"]["status"], "failed")
        self.assertEqual(result["platforms"]["boss"]["reason_code"], "network_error")

    def test_empty_result_reports_shortage(self):
        registry = CollectorRegistry({"boss": lambda: _FakeCollector("boss", [], [])})
        with tempfile.TemporaryDirectory() as tmp:
            result = CollectionOrchestrator({}, db_path=Path(tmp) / "test.db", registry=registry).run(_options())
        self.assertEqual(result["status"], "completed_with_shortage")
        self.assertEqual(result["platforms"]["boss"]["reason_code"], "no_new_jobs")
        self.assertEqual(result["platforms"]["boss"]["new"], 0)

    def test_progress_callback_is_invoked(self):
        progress_calls = []
        events = []
        registry = CollectorRegistry({"boss": lambda: _FakeCollector("boss", events, [_candidate("boss", "new-1")])})
        config = {"_workbench_collect_progress": lambda state: progress_calls.append(state)}
        with tempfile.TemporaryDirectory() as tmp:
            CollectionOrchestrator(config, db_path=Path(tmp) / "test.db", registry=registry).run(_options())
        self.assertGreater(len(progress_calls), 0)

    def test_auto_score_failure_does_not_crash(self):
        events = []
        registry = CollectorRegistry({"boss": lambda: _FakeCollector("boss", events, [_candidate("boss", "new-1")])})
        with tempfile.TemporaryDirectory() as tmp:
            with patch("bosshunter.ai.scorer.score_jobs", side_effect=RuntimeError("score crash")):
                result = CollectionOrchestrator({}, db_path=Path(tmp) / "test.db", registry=registry).run(
                    _options(auto_score=True)
                )
        self.assertEqual(result["status"], "completed_with_errors")
        self.assertEqual(result["collected_job_ids"], ["new-1"])


class _RotatingCollector:
    """模拟一个按关键词边界轮换的采集器：前 N 轮返回 rotation_break，之后完成。"""

    def __init__(self, platform, events, *, turns_until_done, budgets):
        self.platform = platform
        self.events = events
        self.turns_until_done = turns_until_done
        self.budgets = budgets
        self.calls = 0

    def collect(self, request, hooks):
        self.calls += 1
        self.events.append(f"{self.platform}:turn{self.calls}")
        self.budgets.append(request.max_keywords_per_turn)
        if self.calls < self.turns_until_done:
            return PlatformCollectionResult(self.platform, "rotation_break", "rotation_break", "轮换中断")
        return PlatformCollectionResult(self.platform, "completed", "search_exhausted", "已完成")


class RotationOrchestratorTests(TestCase):
    """按关键词边界轮换的编排调度。"""

    def _rotation_options(self):
        options = _options(order=["boss", "liepin"])
        options["platforms"]["boss"]["max_keywords_per_turn"] = 3
        options["platforms"]["liepin"]["max_keywords_per_turn"] = 1
        return options

    def test_rotation_visits_platforms_in_rounds_and_dedups_final_results(self):
        events = []
        budgets = []
        boss = _RotatingCollector("boss", events, turns_until_done=2, budgets=budgets)
        liepin = _RotatingCollector("liepin", events, turns_until_done=2, budgets=budgets)
        registry = CollectorRegistry({"boss": lambda: boss, "liepin": lambda: liepin})
        config = {"collection": {"rotation": {"enabled": True, "keywords_per_turn": {"boss": 3, "liepin": 1}}}}
        with tempfile.TemporaryDirectory() as tmp:
            result = CollectionOrchestrator(
                config, db_path=Path(tmp) / "rotation.db", registry=registry,
            ).run(self._rotation_options())

        self.assertEqual(events, ["boss:turn1", "liepin:turn1", "boss:turn2", "liepin:turn2"])
        # boss 无新增岗位会被补记为 completed_with_shortage（无新岗位）。
        self.assertEqual(result["status"], "completed_with_shortage")
        # 每轮每平台应拿到配置里的关键词预算（config 覆盖 raw options）。
        self.assertEqual(budgets, [3, 1, 3, 1])
        # 轮换中间结果（rotation_break）不应出现在最终 results 里。
        self.assertEqual(len(result["results"]), 2)
        self.assertEqual({r["platform"] for r in result["results"]}, {"boss", "liepin"})
        self.assertEqual({r["status"] for r in result["results"]}, {"completed", "completed_with_shortage"})

    def test_rotation_disabled_runs_each_platform_once(self):
        events = []
        budgets = []
        boss = _RotatingCollector("boss", events, turns_until_done=1, budgets=budgets)
        liepin = _RotatingCollector("liepin", events, turns_until_done=1, budgets=budgets)
        registry = CollectorRegistry({"boss": lambda: boss, "liepin": lambda: liepin})
        with tempfile.TemporaryDirectory() as tmp:
            result = CollectionOrchestrator(
                {}, db_path=Path(tmp) / "rotation.db", registry=registry,
            ).run(self._rotation_options())

        # 未启用轮换时 max_keywords_per_turn 被重置为 0，每个平台只跑一次。
        self.assertEqual(events, ["boss:turn1", "liepin:turn1"])
        self.assertEqual(budgets, [0, 0])
        self.assertEqual(result["status"], "completed_with_shortage")

    def test_rotation_enabled_single_platform_runs_all_keywords(self):
        """单平台采集不应被「每轮 3 个词」的轮换预算截断（# 一开始采集就结束）。"""
        seen = []

        class SingleCollector:
            platform = "boss"

            def collect(self, request, hooks):
                seen.append((request.max_keywords_per_turn, tuple(request.keywords)))
                return PlatformCollectionResult("boss", "completed", "search_exhausted", "已完成")

        config = {"collection": {"rotation": {
            "enabled": True, "keywords_per_turn": {"boss": 3, "liepin": 1},
        }}}
        options = _options(order=["boss"])
        options["platforms"]["boss"]["keywords"] = ["运营", "内容", "研究员", "区块链"]
        registry = CollectorRegistry({"boss": SingleCollector})
        with tempfile.TemporaryDirectory() as tmp:
            result = CollectionOrchestrator(
                config, db_path=Path(tmp) / "single.db", registry=registry,
            ).run(options)

        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0][0], 0, "单平台不应带轮换预算")
        self.assertEqual(seen[0][1], ("运营", "内容", "研究员", "区块链"))
        self.assertEqual(len(result["results"]), 1)
        self.assertNotEqual(result["results"][0]["status"], "rotation_break")

    def test_rotation_passes_completed_combos_back_into_next_turn(self):
        seen = []

        class ComboCollector:
            def __init__(self, platform):
                self.platform = platform
                self.calls = 0

            def collect(self, request, hooks):
                self.calls += 1
                seen.append((self.platform, tuple(request.completed_combos)))
                if self.calls == 1:
                    return PlatformCollectionResult(
                        self.platform, "rotation_break", "rotation_break", "轮换中断",
                        completed_combos=[("北京", "AI")],
                    )
                return PlatformCollectionResult(self.platform, "completed", "search_exhausted", "已完成")

        instances: dict[str, ComboCollector] = {}

        def factory(platform):
            def build():
                # 同一平台跨轮复用同一个实例，才能模拟"第二轮已完成"的行为。
                if platform not in instances:
                    instances[platform] = ComboCollector(platform)
                return instances[platform]
            return build

        registry = CollectorRegistry({"boss": factory("boss"), "liepin": factory("liepin")})
        config = {"collection": {"rotation": {"enabled": True, "keywords_per_turn": {"boss": 1, "liepin": 1}}}}
        with tempfile.TemporaryDirectory() as tmp:
            result = CollectionOrchestrator(
                config, db_path=Path(tmp) / "rotation.db", registry=registry,
            ).run(self._rotation_options())

        # 第一轮两个平台都没拿到已完成词；第二轮 BOSS 应收到自己上一轮回报的词。
        self.assertEqual(seen, [
            ("boss", ()), ("liepin", ()),
            ("boss", (("北京", "AI"),)), ("liepin", (("北京", "AI"),)),
        ])
        self.assertEqual(result["status"], "completed_with_shortage")

    def test_platform_block_stops_rotation_without_cancelling_other_platform(self):
        events = []

        class CaptchaThenCollector:
            platform = "boss"

            def collect(self, request, hooks):
                events.append("boss:blocked")
                return PlatformCollectionResult(self.platform, "blocked", "captcha", "验证码")

        liepin = _RotatingCollector("liepin", events, turns_until_done=2, budgets=[])
        registry = CollectorRegistry({
            "boss": lambda: CaptchaThenCollector(),
            "liepin": lambda: liepin,
        })
        config = {"collection": {"rotation": {"enabled": True, "keywords_per_turn": {"boss": 3, "liepin": 1}}}}
        with tempfile.TemporaryDirectory() as tmp:
            result = CollectionOrchestrator(
                config, db_path=Path(tmp) / "rotation.db", registry=registry,
            ).run(self._rotation_options())

        # BOSS 验证码只结束 BOSS，猎聘仍应跑完自己的轮次到完成。
        self.assertEqual(events, ["boss:blocked", "liepin:turn1", "liepin:turn2"])
        self.assertEqual(result["status"], "completed_with_errors")
        self.assertEqual(result["platforms"]["boss"]["reason_code"], "captcha")
        self.assertEqual(result["platforms"]["liepin"]["status"], "completed")


class RotationConfigNormalizeTests(TestCase):
    """normalize_collection_options 读取 rotation 配置。"""

    def _rotation_config(self, order, enabled=True, per_turn=None):
        return {
            "collection": {"default_order": order, "rotation": {
                "enabled": enabled,
                "keywords_per_turn": per_turn or {},
            }},
            "platforms": {
                "boss": {"enabled": True, "search": {"keywords": ["AI"], "cities": ["北京"]}},
                "liepin": {"enabled": True, "search": {"keywords": ["AI"], "cities": ["北京"]}},
            },
        }

    def test_rotation_enabled_sets_per_platform_budgets(self):
        result = normalize_collection_options(
            self._rotation_config(["boss", "liepin"], per_turn={"boss": 3, "liepin": 1})
        )
        self.assertEqual(result["platforms"]["boss"]["max_keywords_per_turn"], 3)
        self.assertEqual(result["platforms"]["liepin"]["max_keywords_per_turn"], 1)

    def test_rotation_disabled_yields_zero_budgets(self):
        result = normalize_collection_options(
            self._rotation_config(["boss", "liepin"], enabled=False, per_turn={"boss": 3, "liepin": 1})
        )
        self.assertEqual(result["platforms"]["boss"]["max_keywords_per_turn"], 0)
        self.assertEqual(result["platforms"]["liepin"]["max_keywords_per_turn"], 0)

    def test_single_platform_discards_rotation_budget(self):
        result = normalize_collection_options(
            self._rotation_config(["boss", "liepin"], per_turn={"boss": 3, "liepin": 1}),
            {"platform_order": ["boss"], "platforms": {"boss": {}}},
        )
        self.assertEqual(result["platform_order"], ["boss"])
        self.assertEqual(result["platforms"]["boss"]["max_keywords_per_turn"], 0)

    def test_rotation_unlisted_platform_falls_back_to_default_one(self):
        result = normalize_collection_options(
            self._rotation_config(["boss", "liepin"], per_turn={"boss": 3})
        )
        self.assertEqual(result["platforms"]["boss"]["max_keywords_per_turn"], 3)
        self.assertEqual(result["platforms"]["liepin"]["max_keywords_per_turn"], 1)
