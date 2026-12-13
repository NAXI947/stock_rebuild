from dataclasses import replace
from datetime import datetime, timedelta
from io import BytesIO
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from modules.strategy_hermes.simulator import CHINA
from modules.strategy_hermes.stage2.maintenance_store import publish_mapping
from modules.strategy_hermes.stage2.postgres import PostgresLedger
from modules.strategy_hermes.stage2.settings import Settings
from modules.strategy_hermes.workspace_web import API, application

DAYS = ["2026-11-05", "2026-11-06", "2026-11-09", "2026-11-10", "2026-11-11"]


def _table_ready(conn, table):
    row = conn.execute("SELECT to_regclass(%s)", (table,)).fetchone()
    return bool(row and row[0])


def _call(app, method, path_with_query, headers=None):
    path, _, query = path_with_query.partition("?")
    env = {
        "REQUEST_METHOD": method,
        "PATH_INFO": path,
        "QUERY_STRING": query,
        "wsgi.input": BytesIO(b""),
        "CONTENT_LENGTH": "0",
        **(headers or {}),
    }
    captured = {}

    def start_response(status_line, resp_headers):
        captured["status"] = int(status_line.split()[0])
        captured["headers"] = dict(resp_headers)

    body = b"".join(app(env, start_response))
    return captured["status"], captured["headers"], body


class EtfMappingOverviewTests(unittest.TestCase):
    def setUp(self):
        env_file = os.environ.get("STAGE2_TEST_ENV_FILE")
        if not env_file:
            self.skipTest("isolated PostgreSQL test env required")
        self.ns = "stock-v4:test:etf-mapping-overview"
        settings = Settings.read(Path(env_file))
        self.ledger = PostgresLedger(replace(settings, env="test", namespace=self.ns), "FROZEN")
        with self.ledger._connect() as conn:
            for table in ("maintained_mappings", "qmt_live_snapshots", "v22_accounts",
                          "supplier_etf_quote_observations", "left_right_backfill_jobs"):
                if _table_ready(conn, table):
                    if table == "supplier_etf_quote_observations":
                        conn.execute("DELETE FROM supplier_etf_quote_observations WHERE batch_id='batch-etf-map-test'")
                    else:
                        conn.execute(f"DELETE FROM {table} WHERE ns=%s", (self.ns,))
            if _table_ready(conn, "supplier_market_batches"):
                conn.execute("DELETE FROM supplier_market_batches WHERE batch_id='batch-etf-map-test'")
        self.token = "test-etf-mapping-token-0123456789abcdef"

    def tearDown(self):
        with self.ledger._connect() as conn:
            for table in ("maintained_mappings", "qmt_live_snapshots", "v22_accounts",
                          "supplier_etf_quote_observations", "left_right_backfill_jobs"):
                if _table_ready(conn, table):
                    if table == "supplier_etf_quote_observations":
                        conn.execute("DELETE FROM supplier_etf_quote_observations WHERE batch_id='batch-etf-map-test'")
                    else:
                        conn.execute(f"DELETE FROM {table} WHERE ns=%s", (self.ns,))
            if _table_ready(conn, "supplier_market_batches"):
                conn.execute("DELETE FROM supplier_market_batches WHERE batch_id='batch-etf-map-test'")

    def _build_mapping(self, *, version="maintained-map-v1", register_broad=False):
        broad_members = [f"{600000 + i:06d}.SH" for i in range(305)]
        normal_members = ["601001.SH", "601002.SH", "601003.SH"]
        now_iso = "2026-11-10T10:00:00+08:00"
        mapping = {
            "schema_version": "stock-v4-etf-mapping-v1",
            "version": version,
            "candidate_pool": {"version": "candidate-pool-d4-v1", "entry_exposure_floor": "0.15"},
            "sectors": {
                "kaipanla:801001": {
                    "sector_name": "半导体",
                    "members": normal_members,
                    "as_of_date": "2026-11-09",
                    "reported_count": 3,
                    "unresolved_count": 0,
                    "source_batches": ["b1"],
                    "available_at": now_iso,
                },
                "kaipanla:801300": {
                    "sector_name": "人工智算大板块",
                    "members": broad_members,
                    "as_of_date": "2026-11-09",
                    "reported_count": 305,
                    "unresolved_count": 0,
                    "source_batches": ["b2"],
                    "available_at": now_iso,
                },
            },
            "weights": {
                "H30184.CSI": {
                    "as_of_date": "2026-11-09",
                    "complete": True,
                    "rows": [
                        {"code": "601001.SH", "weight": "0.60"},
                        {"code": "601002.SH", "weight": "0.40"},
                    ],
                },
                "931071.CSI": {
                    "as_of_date": "2026-11-09",
                    "complete": True,
                    "rows": [
                        {"code": "600010.SH", "weight": "0.50"},
                        {"code": "600011.SH", "weight": "0.50"},
                    ],
                },
            },
            "products": {
                "512480.SH": {
                    "name": "半导体ETF",
                    "index_code": "H30184.CSI",
                    "index_name": "半导体芯片",
                    "list_status": "L",
                    "source_classification": "纯境内",
                    "catalog_available_at": now_iso,
                    "trade_unit": 100,
                    "rule": {
                        "verified": True, "verified_at": now_iso, "available_at": now_iso,
                        "effective_at": "2026-07-06T00:00:00+08:00", "index_code": "H30184.CSI",
                        "scope": "domestic_passive_sector", "settlement_cycle": "T+1",
                        "price_limit_ratio": "0.1", "review_required": False,
                    },
                },
                "515880.SH": {
                    "name": "通信算力ETF",
                    "index_code": "931071.CSI",
                    "index_name": "人工智能指数",
                    "list_status": "L",
                    "source_classification": "纯境内",
                    "catalog_available_at": now_iso,
                    "trade_unit": 100,
                    "rule": {
                        "verified": True, "verified_at": now_iso, "available_at": now_iso,
                        "effective_at": "2026-07-06T00:00:00+08:00", "index_code": "931071.CSI",
                        "scope": "domestic_passive_sector", "settlement_cycle": "T+1",
                        "price_limit_ratio": "0.1", "review_required": False,
                    },
                },
                "511010.SH": {
                    "name": "国债ETF",
                    "index_code": "000012.SH",
                    "index_name": "国债指数",
                    "list_status": "L",
                    "source_classification": "纯境内",
                    "rule": {"verified": False, "reason": "NAME_EXCLUDED:债"},
                },
                "159999.SZ": {
                    "name": "待复核ETF",
                    "index_code": "H30184.CSI",
                    "index_name": "半导体芯片",
                    "list_status": "L",
                    "source_classification": "纯境内",
                    "rule": {"verified": False, "review_required": True},
                },
            },
            "reference_maintenance": {
                "pending": {
                    "weights:399266.SZ": {"attempts": 5, "error_kind": "NOT_PUBLISHED", "source_missing_since": "2026-11-01"},
                    "aum:2026-11-09": {"attempts": 2, "error_kind": "TIMEOUT"},
                }
            },
        }
        if register_broad:
            mapping["etf_taxonomy"] = {
                "version": "tax-v1",
                "rows": [{
                    "sector_id": "kaipanla:801300",
                    "index_code": "931071.CSI",
                    "family_id": "ai",
                    "canonical_branch_id": "ai-compute",
                    "available_at": now_iso,
                    "evidence_refs": ["https://example.com/931071"],
                }],
            }
        return mapping

    def test_overview_routes_manual_flags_exports_and_cache_invalidation(self):
        now = datetime(2026, 11, 10, 14, 35, tzinfo=CHINA)
        m1 = self._build_mapping(version="maintained-map-v1", register_broad=False)
        publish_mapping(self.ledger, m1, {"status": "PARTIAL"}, at=now - timedelta(hours=2))

        # Seed 3 days of >=500w turnover for 512480.SH and 515880.SH
        with self.ledger._connect() as conn:
            conn.execute(
                """INSERT INTO supplier_market_batches(batch_id,provider,endpoint,scope,body,row_count,collected_at)
                   VALUES(%s,'tickflow','etf_quotes','{}','{}',6,%s)""",
                ("batch-etf-map-test", now - timedelta(minutes=10)),
            )
            for day in ("2026-11-05", "2026-11-06", "2026-11-09"):
                obs = datetime.fromisoformat(f"{day}T14:55:00+08:00")
                for code in ("512480.SH", "515880.SH"):
                    conn.execute(
                        """INSERT INTO supplier_etf_quote_observations(provider,batch_id,code,observed_at,price_cny,amount_cny)
                           VALUES('tickflow','batch-etf-map-test',%s,%s,'1.000','12000000')""",
                        (code, obs),
                    )
            if _table_ready(conn, "v22_accounts"):
                acct = {"positions": {"512480.SH": {"shares": 1000}}, "orders": [], "queue": [], "last_event_at": now.isoformat()}
                conn.execute(
                    """INSERT INTO v22_accounts(ns,config,body) VALUES(%s,'{}',%s)""",
                    (self.ns, json.dumps(acct)),
                )
            if _table_ready(conn, "qmt_live_snapshots"):
                snap = {
                    "account_alias": "hermes-auto",
                    "account_tail": "8888",
                    "snapshot_at": now.isoformat(),
                    "reported_at": now.isoformat(),
                    "allowed_etfs": ["515880.SH"],
                    "strategy_positions": [],
                    "non_strategy_positions": [{"symbol": "512480.SH", "total_shares": 1000, "market_value": "1000"}],
                }
                conn.execute(
                    """INSERT INTO qmt_live_snapshots(ns,account_alias,snapshot_at,reported_at,body,updated_at)
                       VALUES(%s,'hermes-auto',%s,%s,%s,%s)""",
                    (self.ns, now, now, json.dumps(snap), now),
                )

        app = application(self.ledger, self.token, calendar=DAYS)
        headers = {"HTTP_AUTHORIZATION": "Bearer " + self.token}

        # Auth and static asset checks
        self.assertEqual(_call(app, "GET", API + "/etf-mapping")[0], 401)
        self.assertEqual(_call(app, "GET", API + "/etf-mapping?bad=1", headers=headers)[0], 400)
        self.assertEqual(_call(app, "GET", API + "/etf-mapping/export?dataset=unknown", headers=headers)[0], 400)
        s_js, _, b_js = _call(app, "GET", "/etf-mapping.js")
        s_css, _, b_css = _call(app, "GET", "/etf-mapping.css")
        self.assertEqual((s_js, s_css), (200, 200))
        self.assertIn(b"renderEtfMapping", b_js)
        self.assertIn(b"etf-mapping-page", b_css)

        with patch("modules.strategy_hermes.etf_mapping_overview.datetime") as mock_dt:
            mock_dt.now.return_value = now
            mock_dt.fromisoformat = datetime.fromisoformat
            status, _, raw = _call(app, "GET", API + "/etf-mapping", headers=headers)
            self.assertEqual(status, 200, raw)
            data = json.loads(raw)

            self.assertEqual(data["meta"]["mapping_version"], "maintained-map-v1")
            self.assertEqual(data["kpis"]["products"]["total"], 4)
            self.assertEqual(data["kpis"]["products"]["admitted"], 2)
            self.assertEqual(data["kpis"]["sectors"]["broad_blocked_ge15"], 1)
            self.assertEqual(data["kpis"]["qmt_whitelist"]["missing_active_strategy_count"], 1)

            cats = {item["category"] for item in data["tables"]["manual_actions"]}
            self.assertIn("PRODUCT_RULE_REVIEW", cats)
            self.assertIn("BROAD_SECTOR_TAXONOMY", cats)
            self.assertIn("QMT_ACTIVE_NOT_ALLOWED", cats)
            self.assertIn("MAINT_RETRY_EXCEEDED", cats)
            self.assertIn("MAINT_PENDING_AUTO", cats)

            for ds in ("manual_actions", "sectors", "whitelist", "qmt_whitelist"):
                st, _, eraw = _call(app, "GET", f"{API}/etf-mapping/export?dataset={ds}", headers=headers)
                self.assertEqual(st, 200)
                exp = json.loads(eraw)
                self.assertTrue(exp["columns"])
                self.assertTrue(exp["rows"])

            # Publish a new mapping version with broad sector taxonomy registered -> cache invalidates automatically
            m2 = self._build_mapping(version="maintained-map-v2", register_broad=True)
            m2["parent_mapping_version"] = "maintained-map-v1"
            publish_mapping(self.ledger, m2, {"status": "READY"}, at=now + timedelta(seconds=5), expected_parent="maintained-map-v1")
            mock_dt.now.return_value = now + timedelta(seconds=10)
            st2, _, raw2 = _call(app, "GET", API + "/etf-mapping", headers=headers)
            self.assertEqual(st2, 200)
            data2 = json.loads(raw2)
            self.assertEqual(data2["meta"]["mapping_version"], "maintained-map-v2")
            self.assertEqual(data2["kpis"]["sectors"]["broad_blocked_ge15"], 0)
            self.assertEqual(data2["kpis"]["sectors"]["entry_ready"], 2)

    def test_hard_gate_noise_filtering_for_manual_actions(self):
        now = datetime(2026, 11, 10, 14, 35, tzinfo=CHINA)
        m = self._build_mapping(version="maintained-noise-v1", register_broad=True)
        # 1. Extra unrelated index overlapping >=15% on an already ENTRY_READY broad sector must NOT raise HIGH
        # 2. Broad sector overlapping ONLY with a <500w low-turnover ETF must NOT raise HIGH
        # 3. Non-industry broad sector tag ("超跌") gets governance_note & needs_manual=False
        # 4. Superseded aum pending & rejected bond weights:000012.SH pending are filtered out
        # 5. QMT_WHITELIST_SCOPE_DIFF is omitted when active_missing_qmt==0 and non_strategy_overlap==0
        broad_members = [f"{600000 + i:06d}.SH" for i in range(305)]
        low_turn_members = [f"{605000 + i:06d}.SH" for i in range(305)]
        m["sectors"]["kaipanla:801999"] = {
            "sector_name": "超跌",
            "members": broad_members,
            "as_of_date": "2026-11-09",
            "reported_count": 305,
            "unresolved_count": 0,
            "source_batches": ["b3"],
            "available_at": "2026-11-10T10:00:00+08:00",
        }
        m["sectors"]["kaipanla:801998"] = {
            "sector_name": "低成交大板块",
            "members": low_turn_members,
            "as_of_date": "2026-11-09",
            "reported_count": 305,
            "unresolved_count": 0,
            "source_batches": ["b4"],
            "available_at": "2026-11-10T10:00:00+08:00",
        }
        m["weights"]["930001.CSI"] = {
            "as_of_date": "2026-11-09",
            "complete": True,
            "rows": [{"code": "605010.SH", "weight": "0.50"}, {"code": "605011.SH", "weight": "0.50"}],
        }
        m["products"]["515999.SH"] = {
            "name": "低成交主题ETF",
            "index_code": "930001.CSI",
            "index_name": None,
            "list_status": "L",
            "source_classification": "纯境内",
            "catalog_available_at": "2026-11-10T10:00:00+08:00",
            "trade_unit": 100,
            "rule": {
                "verified": True, "verified_at": "2026-11-10T10:00:00+08:00",
                "available_at": "2026-11-10T10:00:00+08:00",
                "effective_at": "2026-07-06T00:00:00+08:00", "index_code": "930001.CSI",
                "scope": "domestic_passive_sector", "settlement_cycle": "T+1",
                "price_limit_ratio": "0.1", "review_required": False,
            },
        }
        m["products"]["512480.SH"]["stats"] = {"aum_verified": True, "aum_as_of": "2026-11-10"}
        m["products"].pop("159999.SZ", None)
        m["reference_maintenance"]["pending"] = {
            "aum:2026-11-05": {"attempts": 4, "error_kind": "FIELD_MISMATCH"},
            "weights:000012.SH": {"attempts": 4, "error_kind": "SOURCE_FAILURE"},
        }
        publish_mapping(self.ledger, m, {"status": "READY"}, at=now - timedelta(hours=2))

        with self.ledger._connect() as conn:
            conn.execute(
                """INSERT INTO supplier_market_batches(batch_id,provider,endpoint,scope,body,row_count,collected_at)
                   VALUES(%s,'tickflow','etf_quotes','{}','{}',6,%s)""",
                ("batch-etf-map-test", now - timedelta(minutes=10)),
            )
            for day in ("2026-11-05", "2026-11-06", "2026-11-09"):
                obs = datetime.fromisoformat(f"{day}T14:55:00+08:00")
                for code, amt in (("512480.SH", "12000000"), ("515880.SH", "12000000"), ("515999.SH", "1000000")):
                    conn.execute(
                        """INSERT INTO supplier_etf_quote_observations(provider,batch_id,code,observed_at,price_cny,amount_cny)
                           VALUES('tickflow','batch-etf-map-test',%s,%s,'1.000',%s)""",
                        (code, obs, amt),
                    )
            if _table_ready(conn, "qmt_live_snapshots"):
                snap = {
                    "account_alias": "hermes-auto",
                    "snapshot_at": now.isoformat(),
                    "reported_at": now.isoformat(),
                    "allowed_etfs": ["512480.SH"],
                    "strategy_positions": [],
                    "non_strategy_positions": [],
                }
                conn.execute(
                    """INSERT INTO qmt_live_snapshots(ns,account_alias,snapshot_at,reported_at,body,updated_at)
                       VALUES(%s,'hermes-auto',%s,%s,%s,%s)""",
                    (self.ns, now, now, json.dumps(snap), now),
                )

        app = application(self.ledger, self.token, calendar=DAYS)
        headers = {"HTTP_AUTHORIZATION": "Bearer " + self.token}
        with patch("modules.strategy_hermes.etf_mapping_overview.datetime") as mock_dt:
            mock_dt.now.return_value = now
            mock_dt.fromisoformat = datetime.fromisoformat
            status, _, raw = _call(app, "GET", API + "/etf-mapping", headers=headers)
            self.assertEqual(status, 200, raw)
            data = json.loads(raw)
            self.assertEqual(data["kpis"]["manual"]["high_count"], 0)
            self.assertEqual(data["kpis"]["manual"]["total_count"], 0)
            sec_map = {r["sector_id"]: r for r in data["tables"]["sectors"]}
            self.assertEqual(sec_map["kaipanla:801999"]["governance_note"], "状态/综合标签或宽基板块，按归属规则不登记单一行业指数")
            self.assertFalse(sec_map["kaipanla:801999"]["needs_manual"])
            self.assertFalse(sec_map["kaipanla:801998"]["needs_manual"])
            self.assertFalse(sec_map["kaipanla:801300"]["needs_manual"])
