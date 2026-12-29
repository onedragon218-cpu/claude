"""핵심 동작 시험(네트워크를 쓰지 않음).  python -m unittest discover -s analyzer/tests -t ."""
import json
import os
import tempfile
import unittest

from analyzer import config, db, pipeline, report, value5
from analyzer.collectors import dart, fnguide

SEED = os.path.join(config.SEED_DIR, "213500")


def sqlite3_connect(path):
    import sqlite3
    c = sqlite3.connect(path)
    c.row_factory = sqlite3.Row
    return c


class T(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False).name
        self.conn = db.connect(self.tmp)

    def tearDown(self):
        self.conn.close()
        os.unlink(self.tmp)

    def test_periods_follow_year(self):
        p = config.periods(2027)
        self.assertEqual(p["past"], list(range(2017, 2027)))
        self.assertEqual(p["future"], [2028, 2029])

    def test_parse_dart_statement(self):
        d = json.load(open(os.path.join(SEED, "dart_2025_11011_CFS.json"), encoding="utf-8"))
        vals = {(y, k): v for (y, per, k, v, col) in dart.parse_statement(d)["values"]}
        self.assertEqual(vals[(2025, "acc_revenue")], 2290040442405.0)
        self.assertEqual(vals[(2024, "acc_eps_basic")], -1278.0)

    def test_half_year_uses_cumulative(self):
        d = json.load(open(os.path.join(SEED, "dart_2026_11012_CFS.json"), encoding="utf-8"))
        vals = {(y, per, k): v for (y, per, k, v, col) in dart.parse_statement(d)["values"]}
        self.assertEqual(vals[(2026, "H1", "acc_revenue")], 1152546492570.0)   # 3개월 값(592,742,934,637)이 아닌 누적
        self.assertEqual(vals[(2025, "H1", "acc_revenue")], 1140635669030.0)   # 전년 같은 기간 누적(최근 12개월 계산용)

    def test_reuse_without_refetch(self):
        r1 = pipeline.analyze("213500", 2026, offline=True, conn=self.conn)
        self.assertGreater(r1["stats"]["new_facts"], 100)
        r2 = pipeline.analyze("213500", 2026, offline=True, conn=self.conn)
        self.assertEqual(r2["stats"]["total_requests"], 0)
        self.assertEqual(r2["stats"]["new_facts"], 0)
        self.assertEqual(r2["stats"]["changed_facts"], 0)
        self.assertTrue(r2["had_data"])

    def test_roe_matches_dart_index(self):
        pipeline.analyze("213500", 2026, offline=True, conn=self.conn)
        roe = db.current_fact(self.conn, "213500", 2025, "roe")["value"]
        self.assertAlmostEqual(roe, 0.562, delta=0.01)   # DART 주요재무지표 ROE 0.562%

    def test_versioning_and_history(self):
        db.put_fact(self.conn, "000001", 2024, "acc_revenue", 100.0, source="DART", source_ref="A")
        self.assertEqual(db.put_fact(self.conn, "000001", 2024, "acc_revenue", 100.0, source="DART", source_ref="A"), "same")
        self.assertEqual(db.put_fact(self.conn, "000001", 2024, "acc_revenue", 110.0, source="DART", source_ref="B",
                                     change_reason="정정 공시"), "changed")
        h = db.history(self.conn, "000001")
        self.assertEqual((h[0]["old_value"], h[0]["new_value"], h[0]["change_reason"]), (100.0, 110.0, "정정 공시"))
        self.assertEqual(len(db.facts(self.conn, "000001", current_only=False)), 2)

    def test_consensus_snapshots_never_overwritten(self):
        self.assertEqual(db.add_consensus(self.conn, "000001", 2027, "eps", 500, "X", "2026-11-01"), 1)
        self.assertEqual(db.add_consensus(self.conn, "000001", 2027, "eps", 999, "X", "2026-11-01"), 0)
        self.assertEqual(db.add_consensus(self.conn, "000001", 2027, "eps", 520, "X", "2027-03-01"), 1)
        rows = self.conn.execute("SELECT value FROM consensus ORDER BY as_of").fetchall()
        self.assertEqual([r[0] for r in rows], [500, 520])
        self.assertEqual(db.latest_consensus(self.conn, "000001")[0]["value"], 520)

    def test_reverify_marks_stale_and_plans_refetch(self):
        pipeline.analyze("213500", 2026, offline=True, conn=self.conn)
        r = db.current_fact(self.conn, "213500", 2024, "acc_revenue")
        db.set_status(self.conn, r["id"], "STALE", "test")
        need = pipeline.plan(self.conn, "213500", config.periods(2026))
        self.assertIn(2024, need["statement_years"])

    def test_no_estimates_in_past_and_report_renders(self):
        res = pipeline.analyze("213500", 2026, offline=True, conn=self.conn)
        self.assertNotIn("ERROR", res["validation"]["summary"])
        html = report.render(report.payload(self.conn, "213500", 2026))
        self.assertIn("한솔제지", html)

    def test_valuation_runs_and_rules(self):
        from analyzer import valuation
        pipeline.analyze("213500", 2026, offline=True, conn=self.conn)
        res = valuation.run(self.conn, "213500", config.periods(2026))
        rows = {r["year"]: r for r in res["rows"]}
        self.assertIn(2025, rows)
        r = rows[2025]
        self.assertGreater(r["values"]["srim"], 0)
        self.assertAlmostEqual(r["ke"], 0.02894 + 0.05, places=6)             # 국고채 2025 + ERP 5%, 베타 1
        self.assertIsNotNone(r["roic"]); self.assertIsNotNone(r["wacc"])
        for y, row in rows.items():                                            # 종합은 3개 이상일 때만
            if row["median"] is not None:
                self.assertGreaterEqual(len(row["values"]), 3)
            for k, v in row["values"].items():
                self.assertGreaterEqual(v, 0)                                  # 음수는 0(주주 몫 없음)으로
                if v == 0:
                    self.assertIn(k, row.get("zero") or [])
        # 2016~2017은 상대가치 적정 배수가 아직 없어야 함(사후 정보 금지)
        self.assertIsNone(rows[2016]["fair"]["per"])

    def test_interest_classification(self):
        d = json.load(open(os.path.join(config.SEED_DIR, "086900", "dart_2025_11011_CFS.json"), encoding="utf-8"))
        keys = {(y, k) for (y, per, k, v, col) in dart.parse_statement(d)["values"]}
        self.assertIn((2025, "acc_int_paid_fin"), keys)
        self.assertNotIn((2025, "acc_int_paid"), keys)    # 재무활동 이자를 영업활동으로 세지 않음

    def test_search_by_name(self):
        from analyzer import search
        pipeline.analyze("213500", 2026, offline=True, conn=self.conn)
        db.ensure_company(self.conn, "213500", "한솔제지")
        self.assertEqual(search.resolve(self.conn, "한솔제지"), "213500")
        self.assertEqual(search.resolve(self.conn, " 한솔 제지 "), "213500")
        self.assertEqual(search.resolve(self.conn, "213500"), "213500")

    def test_naver_parser(self):
        from analyzer.collectors import naver
        page = """<div class="section cop_analysis"><table class="tb_type1 tb_num tb_info"><thead>
        <tr><th rowspan="3">주요재무정보</th><th colspan="4">최근 연간 실적</th><th colspan="6">최근 분기 실적</th></tr>
        <tr><th>2023.12</th><th>2024.12</th><th>2025.12</th><th>2026.12<em>(E)</em></th>
            <th>2025.06</th><th>2025.09</th><th>2025.12</th><th>2026.03</th><th>2026.06</th><th>2026.09<em>(E)</em></th></tr>
        <tr><th>IFRS연결</th></tr></thead><tbody>
        <tr><th><strong>매출액</strong></th><td>21,941</td><td>22,158</td><td>22,900</td><td>23,600</td><td>5,7</td><td>1</td><td>1</td><td>1</td><td>1</td><td>9,999</td></tr>
        <tr><th>ROE(지배주주)</th><td>0.2</td><td>-4.3</td><td>0.6</td><td>5.1</td><td></td><td></td><td></td><td></td><td></td><td>1</td></tr>
        <tr><th>EPS(원)</th><td>74</td><td>-1,278</td><td>163</td><td>1,520</td><td></td><td></td><td></td><td></td><td></td><td>1</td></tr>
        </tbody></table></div>"""
        got = {(o["target_year"], o["metric"], o["value"]) for o in naver.parse(page)}
        self.assertEqual(got, {(2026, "revenue", 23600.0), (2026, "roe", 5.1), (2026, "eps", 1520.0)})

    def test_failed_consensus_is_retried(self):
        db.log_fetch(self.conn, "consensus", "213500", "213500", False, 0, "blocked")
        self.assertFalse(db.fetched_recently(self.conn, "consensus", "213500", 7, ok_only=True))
        db.log_fetch(self.conn, "consensus", "213500", "213500", True, 5)
        self.assertTrue(db.fetched_recently(self.conn, "consensus", "213500", 7, ok_only=True))

    def test_wisereport_parser(self):
        from analyzer.collectors import wisereport
        sample = ('{"JsonData":[{"YYMM":"2025.12(A)","SALES":"22,900.4","OP":"499.3","NP":"38.9","EPS":"163","BPS":"29,322",'
                  '"PER":"50.89","PBR":"0.28","ROE":"0.56","EV":"8.00","MAIN":"IFRS연결"},'
                  '{"YYMM":"2027.12(E)","SALES":"24,465.5","OP":"742.5","NP":"202.5","EPS":"851","BPS":"25,624",'
                  '"PER":"7.77","PBR":"0.26","ROE":"3.36","EV":"7.68","MAIN":"IFRS연결"}]}')
        est, act, basis = wisereport.parse_data(sample)
        e = {(x["target_year"], x["metric"]): x["value"] for x in est}
        self.assertEqual(e[(2027, "eps")], 851.0)
        self.assertEqual(e[(2027, "revenue")], 24465.5)
        self.assertAlmostEqual(e[(2027, "op_margin")], 742.5 / 24465.5 * 100)
        self.assertEqual({x["target_year"] for x in act}, {2025})
        self.assertEqual(basis, "IFRS연결")
        page = "<table><tr><th>투자의견</th><th>목표주가</th><th>EPS</th><th>PER</th><th>추정기관수</th></tr>" \
               "<tr><td>4.00</td><td>10,250</td><td>1,073</td><td>6.16</td><td>2</td></tr></table>"
        self.assertEqual(wisereport.parse_opinion(page)["n"], 2)

    def test_zero_debt_vs_hidden_debt(self):
        """차입금 줄이 없을 때: 이자가 작으면 차입금 0(스튜디오드래곤), 크면 빈칸(메디톡스). 값을 만들지 않는다."""
        from analyzer import valuation
        for code in ("253450", "086900"):
            pipeline.analyze(code, 2026, offline=True, conn=self.conn)
        sd = {r["year"]: r for r in valuation.run(self.conn, "253450", config.periods(2026))["rows"]}
        for y in range(2017, 2026):
            self.assertIsNotNone(sd[y]["roic"], y); self.assertIsNotNone(sd[y]["wacc"], y)
        self.assertEqual(sd[2020]["debt"], 0)
        mt = {r["year"]: r for r in valuation.run(self.conn, "086900", config.periods(2026))["rows"]}
        self.assertIsNone(mt[2019]["roic"]); self.assertIn("roic", mt[2019]["missing"])
        self.assertIsNone(mt[2019]["debt"])

    def test_industry_benchmark_and_stability(self):
        from analyzer import benchmark
        self.assertEqual(benchmark.ecos_item("171"), "C17")
        self.assertEqual(benchmark.ecos_item("59114"), "J59")
        self.assertEqual(benchmark.ecos_item("211"), "C21")
        b = benchmark.for_company("171")
        self.assertEqual(b["debt_ratio"][2025], 96)                 # 한국은행 기업경영분석 C17 2025
        self.assertAlmostEqual(b["icr"][2025], 1.9683)
        self.assertIsNone(benchmark.for_company("999")["item"])    # 자료 없는 업종은 기준선 없음
        pipeline.analyze("213500", 2026, offline=True, conn=self.conn)
        st = report.payload(self.conn, "213500", 2026)["stability"]
        r24 = next(r for r in st["rows"] if r["year"] == 2024)
        self.assertAlmostEqual(r24["icr"], 21991294920 / r24["interest"], places=6)
        self.assertLess(r24["icr"], 1)
        self.assertTrue(any("1배 미만" in w for w in st["warnings"]))

    def test_universe_list_only(self):
        from analyzer import search, universe
        u = universe.load()
        self.assertEqual(len(u), 281)
        self.assertIn(("0126Z0", "삼성에피스홀딩스"), u)                    # 영문이 섞인 종목코드
        self.assertEqual(search.resolve(self.conn, "0126z0"), "0126Z0")
        self.assertEqual(search.resolve(self.conn, "스튜디오드래곤"), "253450")   # 키 없이도 목록에서 이름 검색
        # 목록은 DB에 넣지 않는다(자동 수집 대상 아님)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM companies").fetchone()[0], 0)

    def test_screener_exclusion_rules(self):
        from analyzer import screener
        cases = {("005930", "삼성전자"): None, ("005935", "삼성전자우"): "우선주·기타 종류주",
                 ("00104K", "CJ4우(전환)"): "우선주·기타 종류주", ("0099X0", "IBKS제25호스팩"): "스팩",
                 ("330590", "롯데리츠"): "리츠", ("088260", "이리츠코크렙"): "리츠",
                 ("088980", "맥쿼리인프라"): "인프라펀드", ("415640", "KB발해인프라"): "인프라펀드",
                 ("138040", "메리츠금융지주"): None, ("0126Z0", "삼성에피스홀딩스"): None,
                 ("064550", "바이오인프라"): None}
        for (code, name), want in cases.items():
            self.assertEqual(screener.classify(code, name), want, name)

    def test_krx_listing_parse(self):
        from analyzer.collectors import krx
        import unittest.mock as um, io
        body = '{"block1":[{"full_code":"KR7213500002","short_code":"213500","codeName":"한솔제지","marketEngName":"KOSPI"}]}'
        class R(io.BytesIO):
            def __enter__(self): return self
            def __exit__(self, *a): pass
        with um.patch("urllib.request.urlopen", return_value=R(body.encode())):
            self.assertEqual(krx.fetch(), [{"code": "213500", "name": "한솔제지", "market": "KOSPI", "isin": "KR7213500002"}])
        with um.patch("urllib.request.urlopen", return_value=R(b"LOGOUT")):
            with self.assertRaises(krx.KrxUnavailable):
                krx.fetch()

    def test_risk_rules(self):
        from analyzer import risk
        # 실제 공시 제목(2026-03-24, 코스닥시장본부)
        real = [{"report_nm": "주권매매거래정지기간변경              (상장폐지 사유 발생)", "rcept_dt": "20260324", "rcept_no": "1"},
                {"report_nm": "기타시장안내              (상장폐지 관련)", "rcept_dt": "20260324", "rcept_no": "2"},
                {"report_nm": "기타시장안내(관리종목지정우려종목)              (거래량 미달)", "rcept_dt": "20260324", "rcept_no": "3"}]
        self.assertEqual({k for k, *_ in risk.from_disclosures(real)}, {"상장폐지·실질심사", "거래정지", "관리종목 지정 우려"})
        cleared = [{"report_nm": "주권매매거래정지", "rcept_dt": "20260101", "rcept_no": "1"},
                   {"report_nm": "주권매매거래정지해제", "rcept_dt": "20260102", "rcept_no": "2"},
                   {"report_nm": "관리종목지정(감사의견 거절)", "rcept_dt": "20260301", "rcept_no": "3"},
                   {"report_nm": "관리종목지정해제", "rcept_dt": "20260601", "rcept_no": "4"}]
        self.assertEqual(risk.from_disclosures(cleared), [])
        acc = [{"fs_div": "CFS", "sj_div": "BS", "account_nm": "자본금", "thstrm_amount": "119,013,080,000"},
               {"fs_div": "CFS", "sj_div": "BS", "account_nm": "자본총계", "thstrm_amount": "697,642,267,848"}]
        ratio, cap, eq, basis = risk.from_accounts(acc)          # 한솔제지 2025 연결: 잠식 없음
        self.assertLess(ratio, 0); self.assertEqual(basis, "연결")
        acc2 = [{"fs_div": "OFS", "sj_div": "BS", "account_nm": "자본금", "thstrm_amount": "100"},
                {"fs_div": "OFS", "sj_div": "BS", "account_nm": "자본총계", "thstrm_amount": "40"}]
        self.assertAlmostEqual(risk.from_accounts(acc2)[0], 0.6)
        # 2026-12-04: 변동성 경보는 '참고'(단계 반영 안 함), 재무 요건 추가, 체크 막지 않음
        warn = [{"report_nm": "투자위험종목지정(주가 급등)", "rcept_dt": "20261101", "rcept_no": "1"},
                {"report_nm": "주권매매거래정지(투자위험종목 지정)", "rcept_dt": "20261102", "rcept_no": "2"}]
        fl = [{"type": k} for k, *_ in risk.from_disclosures(warn)]
        self.assertEqual({f["type"] for f in fl}, {"시장 경보"})
        self.assertEqual(risk.level_of(fl), "정상")
        self.assertEqual(risk.level_of([{"type": "거래정지"}]), "주의")
        self.assertEqual(risk.level_of([{"type": "관리종목"}, {"type": "시장 경보"}]), "위험")
        def ann(rev, pti, eq):
            out = [{"fs_div": "CFS", "sj_div": "IS", "account_nm": "매출액", "thstrm_amount": str(rev)}]
            out.append({"fs_div": "CFS", "sj_div": "IS", "account_nm": "법인세차감전 순이익", **dict(zip(("thstrm_amount", "frmtrm_amount", "bfefrmtrm_amount"), map(str, pti)))})
            out.append({"fs_div": "CFS", "sj_div": "BS", "account_nm": "자본총계", **dict(zip(("thstrm_amount", "frmtrm_amount", "bfefrmtrm_amount"), map(str, eq)))})
            return out
        k = lambda items, m="KOSDAQ": {t for t, _ in risk.from_annual(items, m, 2025)}
        self.assertEqual(k(ann(20e8, [1e8, 1e8, 1e8], [100e8] * 3)), {"매출액 기준 미달"})               # 30억 미만
        self.assertEqual(k(ann(50e8, [1e8, 1e8, 1e8], [100e8] * 3)), {"매출액 기준 근접"})               # 60억 미만
        self.assertEqual(k(ann(40e8, [1e8, 1e8, 1e8], [100e8] * 3), "KOSPI"), {"매출액 기준 미달"})       # 유가 50억 미만
        self.assertEqual(k(ann(500e8, [-30e8, -40e8, 5e8], [50e8, 60e8, 100e8])), {"법차손 요건"})       # 2년 > 자본 50%·10억 + 직전 손실
        self.assertEqual(k(ann(500e8, [-30e8, 5e8, 5e8], [50e8, 60e8, 100e8])), {"법차손 근접"})
        self.assertEqual(k(ann(500e8, [-30e8, -40e8, 5e8], [50e8, 60e8, 100e8]), "KOSPI"), set())        # 법차손 요건은 코스닥만
        self.assertEqual(k(ann(500e8, [1e8, 1e8, 1e8], [5e8] * 3)), {"자기자본 10억 미만"})
        # 재무 체력(3년): 좋음 / 보통 / 약함 / 금융업 형식
        def acc3(op, ni, liab, eq, ca=100.0, cl=50.0):
            c3 = ("thstrm_amount", "frmtrm_amount", "bfefrmtrm_amount")
            out = [{"fs_div": "CFS", "sj_div": "IS", "account_nm": "영업이익", **dict(zip(c3, map(str, op)))},
                   {"fs_div": "CFS", "sj_div": "IS", "account_nm": "당기순이익", **dict(zip(c3, map(str, ni)))},
                   {"fs_div": "CFS", "sj_div": "BS", "account_nm": "부채총계", "thstrm_amount": str(liab)},
                   {"fs_div": "CFS", "sj_div": "BS", "account_nm": "자본총계", "thstrm_amount": str(eq)}]
            if ca is not None:
                out += [{"fs_div": "CFS", "sj_div": "BS", "account_nm": "유동자산", "thstrm_amount": str(ca)},
                        {"fs_div": "CFS", "sj_div": "BS", "account_nm": "유동부채", "thstrm_amount": str(cl)}]
            return out
        g = lambda *a, **kw: risk.vitality(acc3(*a, **kw), 2025)
        v = g([10, 5, 3], [5, 3, -1], 150, 100)
        self.assertEqual((v["grade"], v["op_pos"], v["ni_pos"], round(v["debt"], 2), v["cur"]), ("좋음", 3, 2, 1.5, 2.0))
        self.assertEqual(g([10, -5, 3], [5, 3, 1], 150, 100)["grade"], "보통")          # 영업흑자 2/3
        self.assertEqual(g([10, 5, 3], [5, 3, 1], 500, 100)["grade"], "약함")           # 부채비율 500%
        self.assertEqual(g([-10, -5, 3], [5, 3, 1], 50, 100)["grade"], "약함")          # 영업흑자 1/3
        self.assertEqual(g([10, 5, 3], [5, 3, 1], 1500, 100, ca=None)["grade"], "좋음")  # 금융업 형식: 부채비율 판정 안 함

    def test_cross_check_obs_do_not_break_selection(self):
        """WiseReport 교차검증 관측값(보고연도 없음)이 있어도 DART 원본 재해석이 깨지지 않아야 한다(실제 발생한 오류)."""
        pipeline.analyze("213500", 2026, offline=True, conn=self.conn)
        pipeline.record_cross_check(self.conn, "213500", [{"target_year": 2024, "metric": "revenue", "value": 22157.9}],
                                    "https://example/x&sDT=1")
        with open(os.path.join(SEED, "dart_2025_11011_CFS.json"), encoding="utf-8") as f:
            pipeline.ingest_statement(self.conn, "213500", json.load(f))
        self.assertEqual(db.current_fact(self.conn, "213500", 2024, "acc_revenue")["source"], "DART")

    def test_cash_flow_reconciles(self):
        pipeline.analyze("213500", 2026, offline=True, conn=self.conn)
        st = report.payload(self.conn, "213500", 2026)["stability"]
        r = next(x for x in st["rows"] if x["year"] == 2025)
        self.assertAlmostEqual(r["cash_only"], 256.40748607, places=4)
        self.assertAlmostEqual(r["cfo"] + r["cfi"] + r["cff"] + r["fx"], r["cash_chg"], delta=0.5)   # 억원 단위

    def test_xbrl_parser_consolidated_only(self):
        from analyzer.collectors import dart_xbrl as x
        ctx = lambda cid, mem, period, extra="": (f'<xbrli:context id="{cid}"><xbrli:entity><xbrli:segment>'
            f'<xbrldi:explicitMember dimension="ifrs-full:ConsolidatedAndSeparateFinancialStatementsAxis">ifrs-full:{mem}</xbrldi:explicitMember>{extra}'
            f'</xbrli:segment></xbrli:entity><xbrli:period>{period}</xbrli:period></xbrli:context>')
        y25 = "<xbrli:startDate>2025-01-01</xbrli:startDate><xbrli:endDate>2025-12-31</xbrli:endDate>"
        y24 = "<xbrli:startDate>2024-01-01</xbrli:startDate><xbrli:endDate>2024-12-31</xbrli:endDate>"
        q2 = "<xbrli:startDate>2025-04-01</xbrli:startDate><xbrli:endDate>2025-06-30</xbrli:endDate>"
        xml = "<xbrli:xbrl>" + ctx("C25", "ConsolidatedMember", y25) + ctx("C24", "ConsolidatedMember", y24) + \
            ctx("S25", "SeparateMember", y25) + ctx("Q2", "ConsolidatedMember", q2) + \
            ctx("CX", "ConsolidatedMember", y25, '<xbrldi:explicitMember dimension="ifrs-full:ClassesOfPropertyPlantAndEquipmentAxis">ifrs-full:MachineryMember</xbrldi:explicitMember>') + \
            ctx("I25", "ConsolidatedMember", "<xbrli:instant>2025-12-31</xbrli:instant>") + \
            '<dart:AdjustmentsForDepreciationExpense contextRef="C25">700</dart:AdjustmentsForDepreciationExpense>' \
            '<dart:AdjustmentsForDepreciationExpense contextRef="C24">680</dart:AdjustmentsForDepreciationExpense>' \
            '<dart:AdjustmentsForDepreciationExpense contextRef="S25">1</dart:AdjustmentsForDepreciationExpense>' \
            '<dart:AdjustmentsForDepreciationExpense contextRef="Q2">99</dart:AdjustmentsForDepreciationExpense>' \
            '<ifrs-full:DepreciationPropertyPlantAndEquipment contextRef="CX">5</ifrs-full:DepreciationPropertyPlantAndEquipment>' \
            '<dart:AdjustmentsForAmortisationExpense contextRef="C25">20</dart:AdjustmentsForAmortisationExpense>' \
            '<ifrs-full:DepreciationRightofuseAssets contextRef="C25">50</ifrs-full:DepreciationRightofuseAssets>' \
            '<ifrs-full:CurrentLeaseLiabilities contextRef="I25">40</ifrs-full:CurrentLeaseLiabilities>' \
            '<ifrs-full:NoncurrentLeaseLiabilities contextRef="I25">90</ifrs-full:NoncurrentLeaseLiabilities></xbrli:xbrl>'
        got = x.extract(x.parse_instance(xml))
        self.assertEqual(got[(2025, "FY")], {"acc_dep": 700, "acc_amort": 20, "acc_rou_dep": 50, "acc_lease_xbrl": 130})
        self.assertEqual(got[(2024, "FY")], {"acc_dep": 680})          # 분기 3개월 값·별도·다른 차원 값은 제외
        # 2026-12-05: 감가상각비는 차원 없이, 리스부채는 '연결' 축으로 적은 회사 → 감가상각비가 빠지지 않아야 함(묶음마다 범위 선택)
        nd = lambda cid, period: f'<xbrli:context id="{cid}"><xbrli:entity></xbrli:entity><xbrli:period>{period}</xbrli:period></xbrli:context>'
        xml2 = "<xbrli:xbrl>" + nd("N25", y25) + ctx("I25", "ConsolidatedMember", "<xbrli:instant>2025-12-31</xbrli:instant>") + \
            '<ifrs-full:AdjustmentsForDepreciationExpense contextRef="N25">300</ifrs-full:AdjustmentsForDepreciationExpense>' \
            '<entity00126380:AdjustmentsForAmortizationExpense contextRef="N25">40</entity00126380:AdjustmentsForAmortizationExpense>' \
            '<ifrs-full:LeaseLiabilities contextRef="I25">90</ifrs-full:LeaseLiabilities></xbrli:xbrl>'
        got2 = x.extract(x.parse_instance(xml2))
        self.assertEqual(got2[(2025, "FY")], {"acc_dep": 300, "acc_amort": 40, "acc_lease_xbrl": 90})   # 미국식 철자·회사 확장 요소도 받음
        # 2026-12-05-5: 못 찾았을 때 진단 — 보관 ZIP 안 비슷한 이름과 차원 수(상각후원가는 제외)
        import io as _io, zipfile as _zf, tempfile as _tf, unittest.mock as _mk
        xml3 = "<xbrli:xbrl>" + nd("N25", y25) + ctx("CX", "ConsolidatedMember", y25, '<xbrldi:explicitMember dimension="ifrs-full:SegmentsAxis">x:DSMember</xbrldi:explicitMember>') + \
            '<entity00126380:DepreciationOfTangibleAssetsCustom contextRef="N25">7</entity00126380:DepreciationOfTangibleAssetsCustom>' \
            '<entity00126380:DepreciationOfTangibleAssetsCustom contextRef="CX">3</entity00126380:DepreciationOfTangibleAssetsCustom>' \
            '<ifrs-full:FinancialAssetsAtAmortisedCost contextRef="N25">9</ifrs-full:FinancialAssetsAtAmortisedCost></xbrli:xbrl>'
        self.assertEqual(x.extract(x.parse_instance(xml3)), {})
        with _tf.TemporaryDirectory() as td, _mk.patch.object(x, "path_for", lambda c, r: os.path.join(td, "z.zip")):
            buf = _io.BytesIO()
            with _zf.ZipFile(buf, "w") as z:
                z.writestr("a.xbrl", xml3)
            open(os.path.join(td, "z.zip"), "wb").write(buf.getvalue())
            self.assertEqual(x.da_candidates("005930", "1"), ["DepreciationOfTangibleAssetsCustom(차원 없음·연결 1·기타 차원 1)"])

    # ---- 2026-12-06 사업보고서 원문 주석 표(삼성전자 2019 사업보고서 실제 숫자로 만든 DART 원문 XML 모양) ----
    @staticmethod
    def _doc_xml(cd, ca, pd, pa, sd=15201148, sa=2385156, unit="(단위 : 백만원)", head=("당기", "전기"), extra_adj=True, dup=False):
        tr = lambda *c: "<TR>" + "".join(f"<TE>{x}</TE>" if i else f"<TD>{x}</TD>" for i, x in enumerate(c)) + "</TR>"
        adj = lambda d, a, d2, a2: ("<TABLE><TBODY>" + f"<TR><TH>구&nbsp; 분</TH><TH>{head[0]}</TH><TH>{head[1]}</TH></TR>" +
            tr("법인세비용", "8,693,324", "16,815,101") +
            (tr("금융수익", "(3,831,428)", "(3,688,038)") + tr("퇴직급여", "1,171,606", "958,793") if extra_adj else "") +
            tr("감가상각비", d, d2) + tr("무형자산상각비", a, a2) +
            (tr("대손상각비(환입)", "(183,380)", "(48,320)") if extra_adj else "") + tr("계", "37,442,682", "43,604,573") + "</TBODY></TABLE>")
        nature = ("<TABLE>" + tr("구 분", "당기", "전기") + tr("원재료 등의 사용액", "1", "2") + tr("급여", "3", "4") +
                  tr("감가상각비", "99,999,999", "99,999,999") + "</TABLE>")
        seg = ("<TABLE>" + tr("구 분", "CE", "IM", "DS", "계") + tr("감가상각비", "530,719", "1,215,268", "23,584,306", "26,573,816") + "</TABLE>")
        unit_t = f'<TABLE BORDER="0"><TR><TD>{unit}</TD></TR></TABLE>' if unit else ""
        cons = (f'<P>23. 비용의 성격별 분류</P>{unit_t}{nature}<P>29. 현금흐름표 :</P><P>가. 당기 및 전기 중 영업활동현금흐름의 조정내역</P>'
                f'<P>(1) 조<SPAN>정&cr;내역</SPAN></P>{unit_t}{adj(cd, ca, pd, pa)}' + (f"<P>조정내역 계속</P>{unit_t}{adj('1', '1', '1', '1')}" if dup else "") +
                f"<P>31. 부문별 보고</P>{unit_t}{seg}")
        sep = f"<P>29. 현금흐름표 : 조정내역</P>{unit_t}{adj(f'{sd:,}', f'{sa:,}', '1', '1')}"
        return ('<?xml version="1.0" encoding="utf-8"?><DOCUMENT><BODY>'
                '<SECTION-1><TITLE ATOC="Y" AASSOCNOTE="D-0-3-0-0">III. 재무에 관한 사항</TITLE>'
                '<SECTION-2><TITLE ATOC="Y">2. 연결재무제표</TITLE><P>본문</P></SECTION-2>'
                f'<SECTION-2><TITLE ATOC="Y" AASSOCNOTE="D-0-3-3-0">3. 연결재무제표 주석</TITLE><TITLE ATOC="N">1. 일반적 사항</TITLE>{cons}</SECTION-2>'
                '<SECTION-2><TITLE ATOC="Y">4. 재무제표</TITLE><P>별도</P></SECTION-2>'
                f'<SECTION-2><TITLE ATOC="Y">5. 재무제표 주석</TITLE>{sep}</SECTION-2>'
                '<SECTION-2><TITLE ATOC="Y">6. 기타 재무에 관한 사항</TITLE></SECTION-2></SECTION-1></BODY></DOCUMENT>')

    def test_doc_notes_parser(self):
        from analyzer.collectors import dart_doc as d
        r = d.parse_notes(self._doc_xml("26,573,816", "3,023,822", "25,167,112", "1,314,925"))
        self.assertEqual(r["basis"], "CFS")                                  # 별도 주석(15,201,148)이 아니라 연결 주석
        self.assertEqual(r["cur"], {"acc_dep": 26573816e6, "acc_amort": 3023822e6})   # 백만원 → 원, 성격별 분류·부문 표 제외
        self.assertEqual(r["prior"], {"acc_dep": 25167112e6, "acc_amort": 1314925e6})
        self.assertIn("29. 현금흐름표", r["where"])
        r2 = d.parse_notes(self._doc_xml("26,573,816", "3,023,822", "25,167,112", "1,314,925", head=("제 50 기", "제 51 기")))
        self.assertEqual(r2["cur"]["acc_dep"], 25167112e6)                  # 열 순서가 (전기, 당기)면 바꿔 읽음
        bad = [dict(unit=None), dict(head=("구분1", "구분2")), dict(extra_adj=False), dict(dup=True)]
        msgs = ["단위", "열 이름", "찾지 못함", "값이 서로 다름"]
        for kw, msg in zip(bad, msgs):                                       # 하나라도 어긋나면 값을 내지 않음
            with self.assertRaises(d.DocParseError) as cm:
                d.parse_notes(self._doc_xml("26,573,816", "3,023,822", "25,167,112", "1,314,925", **kw))
            self.assertIn(msg, str(cm.exception))
        self.assertEqual((d.num("(183,380)"), d.num("-"), d.num("△1,000"), d.num("12)")), (-183380, 0, -1000, None))
        # 원문 ZIP → 주석 단락만 보관 → 다시 읽어도 같은 결과(목차 아닌 작은 제목에서 단락이 끊기지 않음)
        import io as _io, zipfile as _zf
        buf = _io.BytesIO()
        with _zf.ZipFile(buf, "w") as z:
            z.writestr("20200330003851_00760.xml", "<DOCUMENT><TITLE ATOC=\"Y\">감사보고서</TITLE></DOCUMENT>")
            z.writestr("20200330003851.xml", self._doc_xml("26,573,816", "3,023,822", "25,167,112", "1,314,925").encode("utf-8"))
        kept = d.notes_from_zip(buf.getvalue(), "20200330003851")
        self.assertEqual(d.parse_notes(kept)["cur"]["acc_dep"], 26573816e6)
        self.assertNotIn("별도", kept)

    def _doc_setup(self, docs, ref_dep=35952098e6, ref_am=3155561e6):
        """2019~2021 감가상각 없음, 2022는 본문 값. docs = {보고서 연도: (당기 감가, 당기 무형, 전기 감가, 전기 무형)} (백만원)"""
        import gzip as _gz, tempfile as _tf
        from analyzer.collectors import dart_doc as d
        code = "005930"
        db.ensure_company(self.conn, code, "삼성전자", "00126380")
        for y in (2019, 2020, 2021, 2022):                         # 실제처럼 다음 해 보고서에도 전기 열 매출이 있음
            db.add_observation(self.conn, code, y, "acc_revenue", 1e14, unit="원", basis="CFS", source="DART",
                               source_ref=f"R{y}", report_year=y, col="당기")
            if y < 2022:
                db.add_observation(self.conn, code, y, "acc_revenue", 1e14, unit="원", basis="CFS", source="DART",
                                   source_ref=f"R{y + 1}", report_year=y + 1, col="전기")
        db.add_observation(self.conn, code, 2022, "acc_dep", ref_dep, unit="원", basis="CFS", source="DART", source_ref="R2022", report_year=2022, col="당기")
        db.add_observation(self.conn, code, 2022, "acc_amort", ref_am, unit="원", basis="CFS", source="DART", source_ref="R2022", report_year=2022, col="당기")
        for y in (2019, 2020, 2021, 2022):
            pipeline.select_facts(self.conn, code, y, "FY")
        td = _tf.mkdtemp()
        for ry, (cd, ca, pd, pa) in docs.items():
            with _gz.open(os.path.join(td, f"R{ry}.gz"), "wt", encoding="utf-8") as f:
                f.write(self._doc_xml(f"{cd:,}", f"{ca:,}", f"{pd:,}", f"{pa:,}"))
        import unittest.mock as _mk
        ps = [_mk.patch.object(d, "path_for", lambda c, rc: os.path.join(td, f"{rc}.gz")),
              _mk.patch.object(pipeline, "_report_rcept", lambda conn, c, y, reprt: f"R{y}")]
        for p in ps:
            p.start()
            self.addCleanup(p.stop)
        P = {"past": [2019, 2020, 2021, 2022]}
        pipeline.ensure_doc_da(self.conn, code, P, pipeline.Stats(), allow_fetch=False)
        val = lambda y: (db.current_fact(self.conn, code, y, "acc_dep") or {"value": None})["value"]
        note = lambda y: db.last_fetch(self.conn, "da_status", f"{code}:{y}")["note"]
        return val, note

    def test_doc_da_fills_with_checks(self):
        docs = {2022: (35952098, 3155561, 31285209, 2962152), 2021: (31285209, 2962152, 26966100, 3219500),
                2020: (27115900, 3219500, 26573816, 3023822), 2019: (26573816, 3023822, 25167112, 1314925)}
        val, note = self._doc_setup(docs)
        self.assertEqual(val(2021), 31285209e6)                 # 2022년 보고서 전기 열(가장 최근 보고서) = 2021년 보고서 당기 열
        self.assertEqual(val(2020), 26966100e6)                 # 2021년 보고서 전기 열(고쳐 실은 숫자, 처음 숫자와 0.6% 차이 → 허용)
        self.assertEqual(val(2019), 26573816e6)
        self.assertIn("사업보고서 원문", note(2019))
        self.assertIn("2022년 비교 원문", note(2019))
        f = db.current_fact(self.conn, "005930", 2022, "acc_dep")
        self.assertEqual(f["value"], 35952098e6)                 # 다른 출처가 있는 해는 건드리지 않음
        self.assertTrue(value5.da_from_doc(self.conn, "005930", 2019))   # O탭 '(원문)' 표시
        self.assertFalse(value5.da_from_doc(self.conn, "005930", 2022))
        self.assertIsNone(pipeline._da_other(self.conn, "005930", 2019))  # 원문 값은 다음 검증의 비교 기준으로 쓰지 않음
        # 다시 실행해도(재계산) 값이 늘거나 바뀌지 않음
        n = self.conn.execute("SELECT COUNT(*) FROM observations WHERE col='원문주석'").fetchone()[0]
        pipeline.ensure_doc_da(self.conn, "005930", {"past": [2019, 2020, 2021, 2022]}, pipeline.Stats(), allow_fetch=False)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM observations WHERE col='원문주석'").fetchone()[0], n)
        self.assertEqual(val(2020), 26966100e6)

    def test_doc_da_refuses_on_mismatch(self):
        docs = {2022: (30000000, 3155561, 31285209, 2962152), 2021: (31285209, 2962152, 26573816, 3023822)}
        val, note = self._doc_setup(docs)                         # 검증 연도 원문 33,156억 vs 본문 39,108억 → 15% 차이
        self.assertIsNone(val(2021))
        self.assertIn("5% 초과", note(2021))
        self.assertIn("원문 주석 값을 쓰지 않음", note(2019))

    def test_doc_da_two_reports_disagree(self):
        docs = {2022: (35952098, 3155561, 31285209, 2962152), 2021: (28000000, 2962152, 26573816, 3023822),
                2020: (26573816, 3023822, 25167112, 1314925)}
        val, note = self._doc_setup(docs)
        self.assertIsNone(val(2021))                              # 2021년 보고서 30,962억 vs 2022년 보고서 전기 열 34,247억
        self.assertIn("5% 넘게 다름", note(2021))
        self.assertEqual(val(2020), 26573816e6)                   # 다른 해는 그대로 채움
        self.assertEqual(val(2019), 25167112e6)                   # 2019년 보고서는 없지만 2020년 보고서 전기 열로 채움
        self.assertIn("2020년 보고서 전기 열", note(2019))

    def test_leverage_grading(self):
        pipeline.analyze("253450", 2026, offline=True, conn=self.conn)
        st = report.payload(self.conn, "253450", 2026)["stability"]
        r22 = next(r for r in st["rows"] if r["year"] == 2022)
        # 2022: EBITDA = 영업이익 + 감가상각비 11.5억 + 무형자산상각비 1,499.7억 + 사용권자산상각비 21.8억
        self.assertAlmostEqual(r22["nd_ebitda"], r22["net_debt"] / r22["ebitda"])
        self.assertEqual(r22["lev_grade"], "안전")
        self.assertTrue(any("무형자산상각비가 영업이익보다" in n for n in r22["lev_notes"]))
        r24 = next(r for r in st["rows"] if r["year"] == 2024)
        self.assertEqual(r24["lev_grade"], "미확인")                    # 감가상각비 없음 → 단정하지 않음
        # 판정 규칙 단위 시험
        from analyzer import report as rp
        class BK:
            def __init__(s, d): s.d = d
            def v(s, y, k, per="FY"): return s.d.get((y, k, per))
            def ttm(s, *a): return None
            def latest_interim(s, y): return "H1"
        def grade(nd, op, dep, icr=None, kind="실적"):
            rows = [{"year": 2025, "kind": kind, "net_debt": nd, "icr": icr}]
            bk = BK({(2025, "acc_op", "FY"): op * 1e8, (2025, "acc_dep", "FY"): dep * 1e8, (2025, "acc_eq", "FY"): 1e11,
                     (2025, "acc_op", "H1"): op * 1e8, (2025, "acc_dep", "H1"): dep * 1e8})
            rp.grade_leverage(self.conn, "000000", rows, bk, {})
            return rows[0]
        self.assertEqual(grade(-10, 50, 10)["lev_grade"], "안전")      # 순현금
        self.assertEqual(grade(150, 50, 10)["lev_grade"], "보통")      # 2.5배
        self.assertEqual(grade(210, 50, 10)["lev_grade"], "주의")      # 3.5배
        self.assertEqual(grade(210, 50, 10, icr=0.8)["lev_grade"], "위험")   # 이자보상배율 1 미만과 겹침
        self.assertEqual(grade(300, 50, 10)["lev_grade"], "위험")      # 5배
        g = grade(100, -30, 10)
        self.assertEqual(g["lev_grade"], "위험"); self.assertIsNone(g["nd_ebitda"])   # EBITDA 적자, 계산 불가
        self.assertTrue(grade(100, 50, 10, kind="현재(H1말)")["lev_halfyear"])         # TTM 불가 → 반기 기준 표시

    def test_calibration_factor_and_raw_kept(self):
        import datetime as dt, unittest.mock as um
        from analyzer import calibration
        cal = {"fiscal_year": 2025, "companies": 3, "factors": {
            "revenue": {"0": {"median": 0.98, "n": 3}, "11": {"median": 0.95, "n": 3}},
            "op_income": {"0": {"median": 0.90, "n": 3}, "11": {"median": 0.70, "n": 3}},
            "eps": {"0": {"median": 0.85, "n": 3}, "11": {"median": 0.60, "n": 3}}}}
        today = dt.date(2026, 11, 5)
        from analyzer import valuation
        A = valuation.load_assumptions()
        self.assertEqual(calibration.factor("eps", 2026, today=today, cal=cal)[0], 0.83)      # 기본: 고정 0.83
        self.assertEqual(calibration.factor("revenue", 2026, today=today, cal=cal)[0], 1.0)   # 매출은 할인 안 함
        A2 = dict(A, 컨센서스_보정=dict(A["컨센서스_보정"], 방식="측정"))
        um.patch.object(valuation, "load_assumptions", return_value=A2).start()
        self.addCleanup(um.patch.stopall)
        f, why = calibration.factor("eps", 2026, today=today, cal=cal)      # 올해: 약 2개월 전 → 가장 가까운 0개월
        self.assertEqual(f, 0.85)
        f, why = calibration.factor("eps", 2027, today=today, cal=cal)      # 내년: 14개월 → 측정 범위 밖, 11개월 근사
        self.assertEqual(f, 0.60); self.assertIn("근사", why)
        # 그래프용 값은 보정, DB 컨센서스 원래 값은 그대로
        pipeline.analyze("213500", 2026, offline=True, conn=self.conn)
        db.add_consensus(self.conn, "213500", 2027, "eps", 1000.0, "WiseReport", "2026-11-04")
        with um.patch.object(calibration, "load", return_value=cal):
            pl = report.payload(self.conn, "213500", 2026)
        est = pl["series"]["eps"][2027]["est"]
        self.assertEqual(est["raw"], 1000.0); self.assertAlmostEqual(est["value"], 1000.0 * est["factor"])
        self.assertEqual(self.conn.execute("SELECT value FROM consensus WHERE stock_code='213500' AND target_year=2027 "
                                           "AND metric='eps'").fetchone()[0], 1000.0)

    def test_growth_table(self):
        pipeline.analyze("213500", 2026, offline=True, conn=self.conn)
        for y, rev, op, eps in ((2026, 23488, 686, 1073), (2027, 24465.5, 742.5, 851)):
            for m, v in (("revenue", rev), ("op_income", op), ("eps", eps)):
                db.add_consensus(self.conn, "213500", y, m, v, "WiseReport", "2026-11-04")
        g = report.growth_table(self.conn, config.periods(2026))
        r = next(x for x in g["rows"] if x["code"] == "213500")
        self.assertEqual(r["years"][2025]["kind"], "실적")
        self.assertAlmostEqual(r["years"][2025]["raw"]["revenue"], 22900.40442405)
        self.assertAlmostEqual(r["years"][2026]["raw"]["op_margin"], 686 / 23488 * 100)

    def test_roic_wacc_estimate_is_conservative(self):
        from analyzer import valuation
        pipeline.analyze("253450", 2026, offline=True, conn=self.conn)
        for y, op, bps in ((2027, 588.2, 30000.0), (2028, 690.1, 31000.0)):
            db.add_consensus(self.conn, "253450", y, "op_income", op, "WiseReport", "2026-11-04")
            db.add_consensus(self.conn, "253450", y, "bps", bps, "WiseReport", "2026-11-04")
        rows = valuation.run(self.conn, "253450", config.periods(2026))["rows"]
        base = next(r for r in reversed(rows) if r.get("roic") is not None and not r.get("estimated"))
        est = [r for r in rows if r.get("estimated")]
        self.assertTrue(est)
        for r in est:
            self.assertGreater(r["year"], base["year"])
            self.assertGreaterEqual(r["wacc"], base["wacc"])                  # WACC는 높게
            self.assertGreaterEqual(r["ic"], base["ic"])                      # 투하자본은 크게
            self.assertGreaterEqual(r["tax"], 0.099)            # 법정 한계세율(지방세 포함) — 최저 구간 9%×1.1 이상
            self.assertTrue(any("예상(보수적 추정)" in n for n in r["notes"]))

    def test_consensus_trend_revisions(self):
        P = config.periods(2026)
        rows = [(2026, "op_income", "2026-05-29", 100.0, "억원"), (2026, "op_income", "2026-08-31", 120.0, "억원"),
                (2026, "op_income", "2026-09-30", 118.0, "억원"), (2026, "op_income", "2026-10-30", 110.0, "억원"),
                (2026, "op_income", "2026-11-04", 90.0, "억원"),          # 같은 달 안에서는 마지막 값만 쓴다
                (2026, "op_income", "2026-11-03", 95.0, "억원"),
                (2027, "eps", "2026-08-31", -50.0, "원"), (2027, "eps", "2026-11-04", 30.0, "원"),
                (0, "target_price", "2026-11-04", 5000.0, "원")]
        db.add_consensus_history(self.conn, "000001", rows)
        self.assertEqual(db.add_consensus_history(self.conn, "000001", rows), 0)   # 다시 넣어도 쌓이지 않음
        t = report.consensus_trend(self.conn, "000001", P)
        op = next(x for x in t["summary"] if x["year"] == 2026 and x["metric"] == "op_income")
        self.assertEqual(op["value"], 90.0)
        self.assertAlmostEqual(op["ch"][1], (90 / 110 - 1) * 100)
        self.assertAlmostEqual(op["ch"][3], (90 / 120 - 1) * 100)
        self.assertAlmostEqual(op["ch"][6], (90 / 100 - 1) * 100)
        self.assertIsNone(op["ch"][12])
        self.assertEqual(op["dir"], "하향")
        eps = next(x for x in t["summary"] if x["year"] == 2027 and x["metric"] == "eps")
        self.assertIsNone(eps["ch"][3])
        self.assertEqual((eps["tag"][3], eps["dir"]), ("흑자전환", "상향"))
        self.assertEqual(report._revision(-50, -80), (None, "적자확대"))
        self.assertFalse(report.consensus_trend(self.conn, "999999", P)["available"])

    def test_segments_keywords_and_products(self):
        from analyzer import segments
        from analyzer.collectors import wisereport
        self.assertEqual(segments.auto_keywords("인쇄용지, 특수지"), ["인쇄용지", "특수지"])
        self.assertEqual(segments.auto_keywords("건설부문"), ["건설"])
        self.assertEqual(segments.auto_keywords("제품(수출)"), [])
        self.assertEqual(segments.auto_keywords("드라마 판매"), ["드라마"])
        page = '<h6>주요제품 매출구성(2026 / 06)</h6><script>var chartData1 = [["산업용지",27.34],["건설부문",3.76]];</script>'
        self.assertEqual(wisereport.parse_products(page), ("2026-06", [("산업용지", 27.34), ("건설부문", 3.76)]))

    def test_news_flow_groups_and_clusters(self):
        from analyzer import segments
        db.ensure_company(self.conn, "000001", "가나제지", None)
        db.add_segments(self.conn, "000001", "2026-06", [("산업용지", 30.0, None, "%", None), ("기타", 5.0, None, "%", None)], "테스트")
        db.add_news(self.conn, "000001", [
            {"published": "2026-09-22", "title": "가나제지, 백판지 판매 증가로 산업용지 호조"},
            {"published": "2026-09-23", "title": "산업용지 호조…가나제지 백판지 판매 증가"},
            {"published": "2026-09-25", "title": "가나제지 대표 교체"}], "테스트")
        f = segments.news_flow(self.conn, "000001", "가나제지", "2026-01-01")
        self.assertEqual(f["flow"]["산업용지"]["count"], 2)
        top = f["flow"]["산업용지"]["months"][0]["top"]
        self.assertEqual((len(top), top[0]["n"]), (1, 2))          # 비슷한 제목 2건은 한 묶음
        self.assertTrue(top[0]["link"].startswith("https://search.naver.com/"))   # 링크 없으면 제목 검색
        self.assertEqual(f["flow"]["회사 전반"]["count"], 1)
        self.assertEqual(f["flow"]["기타"]["count"], 0)           # '기타'는 키워드가 없어 아무것도 안 걸림

    def test_peers_by_segment_keywords(self):
        from analyzer import segments
        P = config.periods(2026)
        for code, name, segs in (("000001", "가나제지", [("산업용지", 30.0)]), ("000002", "다라판지", [("백판지, 산업용지", 80.0)]),
                                 ("000003", "마바수출", [("제품(수출)", 90.0)])):
            db.ensure_company(self.conn, code, name, None)
            db.add_segments(self.conn, code, "2026-06", [(n, p, None, "%", None) for n, p in segs], "테스트")
            db.put_fact(self.conn, code, 2025, "revenue", 1000.0, unit="억원", source="derived")
        self.assertEqual(segments.company_metrics(self.conn, "000002", 2025)["revenue"], 1000.0)
        _, gs, _ = segments.groups(self.conn, "000001")
        pr = segments.peers(self.conn, "000001", P, gs)
        cands = pr["by_segment"]["산업용지"]
        self.assertEqual([c["code"] for c in cands], ["000002"])
        self.assertEqual(cands[0]["match"], "사업부 일치")

    def test_news_google_rss_parse(self):
        from analyzer.collectors import news
        rss = """<rss><channel><item><title>가나제지 증설 - 한국경제</title><link>https://news.google.com/x</link>
        <pubDate>Tue, 22 Sep 2026 01:00:00 GMT</pubDate><source url="https://hankyung.com">한국경제</source></item></channel></rss>"""
        orig = news._get
        news._get = lambda url, headers=None: rss
        try:
            n, items = news.google("가나제지", __import__("datetime").date(2026, 9, 1), __import__("datetime").date(2026, 9, 30))
        finally:
            news._get = orig
        self.assertEqual(n, 1)
        self.assertEqual(items[0], {"published": "2026-09-22", "title": "가나제지 증설", "link": "https://news.google.com/x", "press": "한국경제"})

    def test_good6_keys_and_marks(self):
        from analyzer import goodco
        pipeline.import_seed(self.conn, "213500", 2026)
        g = goodco.good6(self.conn, "213500", config.periods(2026))
        self.assertEqual(set(g["rows"]), {"one", "two", "three", "roa", "rel", "four", "five", "six"})   # 7조건 + 참고 줄
        self.assertEqual(g["n_conditions"], 7)
        for k, r in g["rows"].items():
            m = r["mark"]
            if k == "rel":                                          # 참고 줄은 판정 기호가 아님(점수에 안 들어감)
                self.assertFalse(m.startswith("✓"), m)
                continue
            self.assertTrue(m in ("✓", "△", "✗", "조사") or m.startswith("판정 못 함") or m == "✓(컨센 기준)", m)
        self.assertEqual(g["rows"]["five"]["mark"], "조사")        # ⑥(내부 five)은 코드가 채우지 않음
        self.assertIn("레버리지", g["rows"]["rel"]["text"])
        self.assertEqual(g["score"], sum(1 for k in goodco.SCORED if g["rows"][k]["mark"].startswith("✓")))
        # M탭 전체 회사 보기: 같은 판정식 그대로, 점수순
        ga = goodco.good_all(self.conn, config.periods(2026))
        r = next(x for x in ga["rows"] if x["code"] == "213500")
        self.assertEqual(r["score"], g["score"])
        self.assertEqual(r["marks"], {k: g["rows"][k]["mark"] for k in goodco.SCORED})
        self.assertEqual([x["score"] for x in ga["rows"]], sorted([x["score"] for x in ga["rows"]], reverse=True))

    def test_good6_rule_three(self):
        from analyzer import goodco
        self.assertEqual(goodco.rule_three([5, 8, 7], [], 20), "△")
        self.assertEqual(goodco.rule_three([5, 7, 8], [], 20), "✓")
        self.assertEqual(goodco.rule_three([8, 7, 5], [], 20), "✗")
        self.assertEqual(goodco.rule_three([8, 7, 5], [25], 20), "✓")   # 컨센 추정이 정점을 넘으면 ✓

    def test_good6_rule_six_single_source(self):
        from analyzer import goodco
        self.assertEqual(goodco.rule_six(1000, 0, 500, 600, 1)[0], "판정 못 함(원천 대기)")
        self.assertEqual(goodco.rule_six(1000, 0, 500, 600, 5)[0], "✓(컨센 기준)")    # 1000/7.8=128 < 415
        self.assertEqual(goodco.rule_six(10000, 0, 500, 600, 5)[0], "✗")
        self.assertTrue(goodco.rule_six(1000, 0, 500, 600, None)[1].endswith("원천 수 미확인"))

    def test_value5_face_values_from_seed(self):
        from analyzer import value5
        fb = value5.face_by_year("213500")
        r = fb[2025]
        self.assertAlmostEqual(r["recv"], 335510484604)
        self.assertAlmostEqual(r["inv"], 372909723854)
        self.assertAlmostEqual(r["pay"], 152423586979)
        self.assertAlmostEqual(r["nci"], 421310695)
        self.assertAlmostEqual(r["debt_cur"], 517645292384)     # 단기차입금및사채
        self.assertAlmostEqual(r["div"], 11889153400)

    def test_value5_xbrl_notes(self):
        from analyzer import value5
        ctx = lambda cid, dims, inst: (f'<xbrli:context id="{cid}"><xbrli:entity><xbrli:segment>' +
            "".join(f'<xbrldi:explicitMember dimension="{a}">{m}</xbrldi:explicitMember>' for a, m in dims) +
            f'</xbrli:segment></xbrli:entity><xbrli:period>{inst}</xbrli:period></xbrli:context>')
        I = "<xbrli:instant>2025-12-31</xbrli:instant>"
        D = "<xbrli:startDate>2025-01-01</xbrli:startDate><xbrli:endDate>2025-12-31</xbrli:endDate>"
        C = ("ifrs-full:ConsolidatedAndSeparateFinancialStatementsAxis", "ifrs-full:ConsolidatedMember")
        xml = "".join([
            ctx("c1", [C, ("ifrs-full:ClassesOfPropertyPlantAndEquipmentAxis", "ifrs-full:LandMember")], I),
            ctx("c2", [C, ("ifrs-full:ClassesOfPropertyPlantAndEquipmentAxis", "ifrs-full:BuildingsMember")], I),
            ctx("c3", [C, ("ifrs-full:ClassesOfPropertyPlantAndEquipmentAxis", "ifrs-full:MachineryMember")], I),
            ctx("c4", [C, ("ifrs-full:MaturityAxis", "ifrs-full:LaterThanOneYearAndNotLaterThanTwoYearsMember")], I),
            ctx("c5", [C, ("ifrs-full:MaturityAxis", "ifrs-full:LaterThanTwoYearsAndNotLaterThanThreeYearsMember")], I),
            ctx("c6", [C], D),
            ctx("s1", [("ifrs-full:ConsolidatedAndSeparateFinancialStatementsAxis", "ifrs-full:SeparateMember"),
                       ("ifrs-full:ClassesOfPropertyPlantAndEquipmentAxis", "ifrs-full:LandMember")], I),
            '<ifrs-full:PropertyPlantAndEquipment contextRef="c1">100</ifrs-full:PropertyPlantAndEquipment>',
            '<ifrs-full:PropertyPlantAndEquipment contextRef="c2">200</ifrs-full:PropertyPlantAndEquipment>',
            '<ifrs-full:PropertyPlantAndEquipment contextRef="c3">300</ifrs-full:PropertyPlantAndEquipment>',
            '<ifrs-full:PropertyPlantAndEquipment contextRef="s1">999</ifrs-full:PropertyPlantAndEquipment>',
            '<ifrs-full:Borrowings contextRef="c4">40</ifrs-full:Borrowings>',
            '<ifrs-full:Borrowings contextRef="c5">50</ifrs-full:Borrowings>',
            '<ifrs-full:InterestExpense contextRef="c6">7</ifrs-full:InterestExpense>'])
        r = value5.notes_from_xml(xml)[2025]
        self.assertEqual((r["land"], r["bldg"], r["mat2"], r["mat3"], r["interest"]), (100, 500, 40, 50, 7))

    def test_value5_compute_rules(self):
        from analyzer import value5
        base = dict(kind="실적", op=100.0, ni=10.0, eq=1000.0, liab=500.0, nci=0.0, shares=10.0, da=20.0, capex=20.0,
                    wc=50.0, cash_st=100.0, recv=100.0, inv=100.0, land=100.0, bldg=100.0, nd=200.0, interest=5.0,
                    mat1=10.0, mat2=10.0, mat3=10.0, rf=0.03, wacc=0.08, div=0.0)
        Y = {y: dict(base, year=y, op=float(o), tax=0.22, fcff=float(o) * 0.78) for y, o in zip(range(2010, 2026), range(160, 0, -10))}   # 2010 160 … 2025 10
        data = {"years": Y, "order": sorted(Y), "price": 50.0, "stress_from": 2006, "stress_to": 2025, "g": 0.0}
        bad, by, n = value5.stress_op(data)
        self.assertEqual((n, bad, by), (16, 40.0, 2022))   # 16년 중 하위 20% = ceil(16×0.2)=4번째로 낮은 값(10·20·30·40)
        r = value5.compute(data)["rows"][2025]
        fcff = 10 * 0.78                                   # 감가상각 = 설비투자, 운전자본 변화 0
        fn = sum(o * 0.78 for o in (50, 40, 30, 20, 10)) / 5
        self.assertAlmostEqual(r["fcff"], fcff)
        self.assertAlmostEqual(r["fcff_n"], fn)
        self.assertAlmostEqual(r["dcf"], (fn / 0.08 - 200) / 10)       # 23.4 ÷ 0.08 − 200 = 92.5 → 9.25원
        self.assertEqual(r["asset"], 0.0)                # (100+85+60+100+30 − 500)/10 < 0 → 0
        self.assertIn("asset", r["no_equity"])
        st = (40 * 0.78 / 0.08 - 200) / 10               # ④ = (불황 40 × 0.78 ÷ 0.08 − 200)/10 = 19
        self.assertAlmostEqual(r["stress"], st)
        short = max(0, 3 * 5 + 30 - 3 * fn)              # 15 + 30 − 70.2 < 0 → 0
        self.assertAlmostEqual(r["risk"], st * 10 / (10 + short / 50))
        ke = 0.08
        self.assertAlmostEqual(r["rim"], (1000 + (0.01 - ke) * 1000 * 0.6 / (1 + ke - 0.6)) / 10)

    def test_value5_normal_roe_and_ev_multiple(self):
        from analyzer import value5
        Y = {}
        for y, ni, px in zip(range(2019, 2026), (50, 100, 150, 80, 40, 30, 20), (30, 40, 50, 60, 70, 80, 90)):
            Y[y] = dict(year=y, kind="실적", op=100.0, da=20.0, ni=float(ni), eq=1000.0, liab=0.0, nci=0.0, shares=10.0, nd=200.0,
                        px_raw=float(px), rf=0.03, wacc=0.08, tax=0.22, fcff=None)
        Y[2026] = dict(year=2026, kind="전망", op=200.0, da=20.0, ni=100.0, div=0.0, shares=10.0, nd=200.0, nci=0.0, rf=0.03, wacc=0.08, tax=0.22)
        data = {"years": Y, "order": sorted(Y), "price": 50.0, "stress_from": 2006, "stress_to": 2025, "g": 0.0}
        out = value5.compute(data)
        R = out["rows"]
        # ⑥ 2021~2025 ROE .15 .08 .04 .03 .02 → 중앙값 .04, 최근 3년 평균 .03
        self.assertAlmostEqual(R[2025]["nroe"], 0.04)
        self.assertAlmostEqual(R[2025]["roe3"], 0.03)
        ke, w = 0.08, 0.6
        self.assertAlmostEqual(R[2025]["nrim"], (1000 + (0.04 - ke) * 1000 * w / (1 + ke - w)) / 10)
        self.assertAlmostEqual(R[2025]["nrim_w1"], 1000 * 0.04 / ke / 10)
        self.assertIsNone(R[2020].get("nrim"))           # 2년뿐 → 빈칸
        self.assertIn("nrim", R[2026]["why"])            # 전망 연도는 계산 안 함
        # ⑦ 연말 배수 = (10 × 종가 + 200) ÷ 120 → 2019 4.17 … 2025 9.17, 7년 중앙 6.67(2022), 최저 4.17
        self.assertAlmostEqual(R[2025]["ev_med"], 800 / 120)
        self.assertAlmostEqual(R[2025]["ev"], (120 * 800 / 120 - 200) / 10)       # 60원
        self.assertAlmostEqual(R[2025]["ev_lo"], (120 * 500 / 120 - 200) / 10)    # 30원
        self.assertIn("ev", R[2022]["why"])              # 4년뿐 → 빈칸
        self.assertAlmostEqual(R[2026]["ev"], (220 * 800 / 120 - 200) / 10)       # 전망 = 보정 영업이익 + 감가상각, 배수는 2025년까지
        im = out["implied"]                              # PBR = 50 × 10 ÷ 1000 = 0.5
        self.assertAlmostEqual(im["pbr"], 0.5)
        self.assertAlmostEqual(im["roe_w1"], 0.04)
        self.assertAlmostEqual(im["ev_now"], 700 / 120)
        Y[2025]["op"] = -30.0                                   # EBITDA = −30 + 20 ≤ 0 → 지금 배수 없음, 이유 표시
        im2 = value5.compute(data)["implied"]
        self.assertIsNone(im2["ev_now"]); self.assertEqual(im2["ev_now_why"], "2025년 EBITDA 0 이하(적자)")
        self.assertEqual([c["year"] for c in im["cons_roe"]], [2026])       # 앞으로 3년 중 있는 해만
        self.assertAlmostEqual(im["cons_med"], 100 / 1050)                  # 보정 순이익 ÷ 평균 자본(1000→1100)
        self.assertEqual((im["nroe_min"], im["ev_min_n"]), (3, 5))

    def test_stability_warning_only_recent_5_years(self):
        pipeline.import_seed(self.conn, "086900", 2026)
        st = report.payload(self.conn, "086900", 2026)["stability"]
        self.assertFalse(any("이자보상배율" in w for w in st["warnings"]))       # 2020년은 5년보다 오래됨 → 상단 경고 없음
        self.assertTrue(any("2020년" in w for w in st["old_warnings"]))
        self.assertEqual(st["warn_from"], 2021)

    def test_batch_job_stops_before_next_company(self):
        from analyzer import server
        with server.JOB_LOCK:
            server.JOB.update(running=True, total=2, done=0, results=[], stop=True, stopped=False, finished_at=None)
        server._update_all([("000001", "가"), ("000002", "나")], 2026, False)
        self.assertTrue(server.JOB["stopped"])
        self.assertEqual((server.JOB["done"], server.JOB["running"]), (0, False))   # 중지 요청이 있으면 다음 기업을 시작하지 않음

    def test_upvalue_rising_and_tiers(self):
        from analyzer import upvalue
        self.assertEqual(upvalue.rising([1, 2, 3, 4], "%")[0], True)
        self.assertEqual(upvalue.rising([1, 2, 2, 4], "%")[0], False)          # 같으면 우상향 아님
        self.assertEqual(upvalue.rising([-100, 50, 80, 100], "%", 20)[0], True)  # 적자 → 흑자(턴어라운드), 이 구간은 % 문턱 제외
        self.assertEqual(upvalue.rising([100, 110, 115, 130], "%", 6)[0], False)   # 110→115 = +4.5% < 6%
        self.assertEqual(upvalue.rising([5, 5.5, 6.5, 7], "%p", 0.5)[0], True)
        self.assertIsNone(upvalue.rising([1, 2, None, 4], "%")[0])
        row = {"price": 10000.0, "series": {m: [1, 2, 3, 4] for m in upvalue.METRICS},
               "roe": [8.0, 10.0, 15.0], "bps": [10000.0, 11000.0, 12000.0]}
        c = upvalue.classify(row)
        # 적정가 = ROE × 0.1 × 0.83 × BPS → 6,640 / 9,130 / 14,940
        self.assertEqual([round(v) for v in c["fair"]], [6640, 9130, 14940])
        self.assertEqual(c["tier"], 2)                   # 내후년 기준에서야 쌈 → 1차
        self.assertEqual(upvalue.classify(row, factor=False)["tier"], 1)   # 보정 끄면 내년 기준 11,000 > 10,000 → 2차
        row["series"]["eps"] = [1, 2, None, 4]
        self.assertEqual(upvalue.classify(row)["status"], "자료 부족")
        self.assertIn("내년 컨센서스", upvalue.classify(row)["why"])
        row["series"]["roe"] = [9, 8, 7, 6]                 # 있는 값으로 이미 우상향이 깨지면 자료 부족보다 탈락이 먼저
        self.assertEqual(upvalue.classify(row)["status"], "우상향 아님")
        row["series"]["roe"] = [10, 11, 12, 13]
        self.assertEqual(upvalue.classify(row, use=("roe",))["status"], "통과")
        # 화면 U: 그해 적정가 = 10년 최저 PBR × BPS(그해 컨센서스)
        row["minpbr"] = {"pbr": 0.9}
        self.assertEqual([round(v) for v in upvalue.minpbr_fair(row)], [9000, 9900, 10800])
        row["minpbr"] = None
        self.assertEqual(upvalue.minpbr_fair(row), [None, None, None])

    def test_min_pbr_from_year_end(self):
        from analyzer import goodco
        class FakeD:
            cy = 2026
            years = list(range(2014, 2026))                    # 2014~2025 — 최근 10개 연도는 2016~2025
            pb = {2014: 0.2, 2015: 0.3, 2018: 0.5, 2020: 0.6, 2025: 0.9}
            def v(self, y, k, per="FY"):
                if k == "market_cap":
                    return self.pb.get(y, 1.0) * 100.0        # 억
                if k == "bps":
                    return 20000.0 if y == 2025 else None
                return None
            def eok(self, y, k, per="FY"):
                return 100.0 if k == "acc_eq_owner" else None
            def st(self, y, k, per="FY"):
                return "VERIFIED"
        m = goodco.min_pbr(FakeD())
        self.assertEqual((m["pbr"], m["year"], m["n"]), (0.5, 2018, 10))   # 2014·2015는 10년 밖
        self.assertEqual((m["bps"], m["bps_year"]), (20000.0, 2025))
        self.assertAlmostEqual(m["price"], 10000.0)

    def test_year_rollover_and_rf_override(self):
        import datetime as _d, json as _j, tempfile
        from unittest import mock
        from analyzer import config, rates
        class D(_d.date):
            pass
        for today, by in ((_d.date(2027, 3, 31), 2026), (_d.date(2027, 4, 1), 2027), (_d.date(2026, 11, 13), 2026)):
            D.today = classmethod(lambda cls, t=today: t)
            with mock.patch.object(config._dt, "date", D):
                self.assertEqual(config.periods()["base_year"], by)
        self.assertEqual(config.periods(2030)["base_year"], 2030)          # 화면에서 고른 기준 연도는 그대로
        A = {"무위험수익률_국고채10년": {"_설명": "x", "2025": 2.8, "2026": 3.1}}
        with tempfile.TemporaryDirectory() as d, mock.patch.object(config, "DATA_DIR", d):
            self.assertFalse(rates.info(A, 2027)["ok"])
            self.assertEqual(rates.info(A, 2027)["used"], 2026)
            with open(os.path.join(d, "rates.json"), "w", encoding="utf-8") as f:
                _j.dump({"kr10y": {"2026": 3.2, "2027": 3.4}}, f)
            t, src = rates.table(A)
            self.assertEqual((t[2025], t[2026], t[2027]), (2.8, 3.2, 3.4))   # ECOS 값이 설정 파일 값을 덮어씀
            self.assertEqual(src[2027], "ECOS 자동")
            from analyzer import valuation
            self.assertEqual(valuation._rf(A, 2027), (0.034, None))

    def test_update_selected_companies_only(self):
        import http.client, threading, time
        from http.server import ThreadingHTTPServer
        from unittest import mock
        from analyzer import server
        from analyzer import collectlock
        got = []
        def fake(codes, by, fresh, mode="full"):
            got.append((codes, fresh))
            collectlock.release()
            with server.JOB_LOCK:
                server.JOB["running"] = False
        conn = db.connect(); names = {r["stock_code"]: r["name"] for r in conn.execute("SELECT stock_code, name FROM companies")}; conn.close()
        pick = sorted(names)[:1]
        tmpd = tempfile.mkdtemp()
        with mock.patch.object(server, "_update_all", fake), mock.patch.object(config, "DATA_DIR", tmpd):
            srv = ThreadingHTTPServer(("127.0.0.1", 0), server.H)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                def post(body):
                    c = http.client.HTTPConnection("127.0.0.1", srv.server_port, timeout=10)
                    b = json.dumps(body).encode()
                    c.request("POST", "/api/update-all?fresh=1", body=b, headers={"Content-Type": "application/json", "Content-Length": str(len(b)), "Origin": f"http://127.0.0.1:{srv.server_port}"})
                    r = c.getresponse(); d = json.loads(r.read() or b"{}"); c.close(); return r.status, d
                st, d = post({"codes": pick + ["999999"]})
                self.assertEqual((st, d.get("kind")), (200, "선택 갱신"))
                for _ in range(50):
                    if got: break
                    time.sleep(0.05)
                self.assertEqual([c for c, _ in got[0][0]], pick)       # DB에 없는 코드는 빠지고 고른 기업만
                self.assertTrue(got[0][1])
                st, d = post({"codes": ["999999"]})
                self.assertEqual(st, 400)
            finally:
                srv.shutdown(); srv.server_close()

    def test_update_price_runs_during_background_collect(self):
        """2026-11-27 회귀: [주가만 새로 받기]가 늘 '다른 수집이 진행 중'으로 거절되던 문제 — 백그라운드 수집 중에도 시작하고 그 잠금은 건드리지 않음"""
        import http.client, threading, time
        from http.server import ThreadingHTTPServer
        from unittest import mock
        from analyzer import server, collectlock, pipeline
        from analyzer.collectors import kiwoom
        gaps = []
        def fake_price(code, by, conn=None):
            gaps.append(kiwoom._GAP)
            return {"ok": True, "stats": {"total_requests": 0, "new_facts": 0, "changed_facts": 0, "notes": []}}
        tmpd = tempfile.mkdtemp()
        with mock.patch.object(pipeline, "update_price", fake_price), mock.patch.object(config, "DATA_DIR", tmpd):
            self.assertTrue(collectlock.acquire("background", kind="백그라운드 수집", total=5))
            lock_before = open(collectlock.lock_path(), encoding="utf-8").read()
            srv = ThreadingHTTPServer(("127.0.0.1", 0), server.H)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                c = http.client.HTTPConnection("127.0.0.1", srv.server_port, timeout=10)
                c.request("POST", "/api/update-price", body=b"{}", headers={"Content-Type": "application/json", "Content-Length": "2", "Origin": f"http://127.0.0.1:{srv.server_port}"})
                r = c.getresponse(); d = json.loads(r.read() or b"{}"); c.close()
                self.assertNotIn("error", d)
                self.assertTrue(d.get("running"))
                self.assertIn("주가만 새로 받기(전체)", d.get("kind", ""))
                for _ in range(200):
                    with server.JOB_LOCK:
                        if not server.JOB["running"]: break
                    time.sleep(0.05)
                self.assertTrue(gaps)
                self.assertEqual(set(gaps), {1.0})                         # 다른 수집과 겹치면 키움 간격을 넓힘(줄이지 않음)
                self.assertEqual(kiwoom._GAP, 0.35)                         # 끝나면 원래 간격으로
                self.assertEqual(open(collectlock.lock_path(), encoding="utf-8").read(), lock_before)   # 백그라운드 잠금은 그대로
            finally:
                srv.shutdown(); srv.server_close()
                os.remove(collectlock.lock_path())

    def test_research_prompt_sections(self):
        """2026-11-27 매수 판단 조사 프롬프트: 구성 1~8·공통 점검 ①~⑬·탭별 무너질 조건·업종 추가 질문이 들어가고, DB는 읽기만"""
        from analyzer import research
        conn = db.connect(); P = config.periods(None)
        code = conn.execute("SELECT stock_code FROM companies ORDER BY stock_code").fetchone()[0]
        n_before = conn.execute("SELECT COUNT(*) FROM facts").fetchone()[0]
        for tab in ("J", "P", "Q", "U"):
            t = research.build(conn, code, P, tab, "테스트 이유 한 줄")
            for h in ("## 1. 목적", "## 2. 앱이 이미 아는 사실", "## 3. 이 회사가 뽑힌 이유", "## 4. 투자 논지와 믿음",   # v4(2026-12-06)
                      "## 5. 먼저 확인할 것", "## 6. 공통 점검", "## 7. 업종 질문", "## 8. 지킬 것", "## 9. 답 형식"):
                self.assertIn(h, t)
            for a, _ in research.CHECKS:
                self.assertIn(a, t)
            self.assertIn(research.BREAK[tab][0][:20], t)
            self.assertIn("테스트 이유 한 줄", t)
            self.assertIn(f"{tab}-{code}-", t)                       # 요청 번호
            self.assertIn("3단 판정", t); self.assertIn("신뢰도(공식 공시", t); self.assertIn("필요한 성장 =", t)   # 논지 계산 재료(앱 숫자)
            self.assertIn("실제 전방 산업 확인", t); self.assertIn("업종 질문 3~5개 만들기", t)   # v4.1: 업종코드 질문 목록 대신 AI가 정함
            self.assertNotIn("나프타", t)
            self.assertIn("## 10. 이어서 조사할 질문", t); self.assertIn("최대 5개", t); self.assertIn("-2차", t)   # 2026-12-01
        last = research.follow_up_section("P-000000-2026-12-01", "x", "000000", None, round_no=5)
        self.assertIn("최종 정리", " ".join(last)); self.assertNotIn("후속 프롬프트 최대", " ".join(last))
        self.assertEqual(research.industry("201")[0], "석유정제·화학")   # 업종코드만으론 반도체 소재(20121 산업용 가스)도 화학 → 7절 보정 지시
        self.assertEqual(research.industry("171")[0], "펄프·종이")
        self.assertEqual(research.industry(None)[1], research.GENERIC_INDUSTRY)
        with self.assertRaises(ValueError):
            research.build(conn, "999999", P, "P", "")
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM facts").fetchone()[0], n_before)
        conn.close()

    def test_profile_wr_none_not_alarm_and_home_code(self):
        """2026-11-28: 기업개요 칸이 원래 없는 회사(리츠 등)는 실패·경보로 세지 않고 30일 뒤 다시 / 앱 첫 화면 종목은 config.HOME_CODE"""
        import datetime as _dt, http.client, threading
        from http.server import ThreadingHTTPServer
        from unittest import mock
        from analyzer import profile, sourcehealth, server
        conn = db.connect()
        conn.execute("DELETE FROM fetch_log WHERE source='profile_wr' AND key LIKE 'TST%'")
        self.assertTrue(profile._wr_due(conn, "TST001"))                                     # 기록 없음 → 받음
        db.log_fetch(conn, "profile_wr", "TST001", "TST001", False, 0, profile.WR_NONE)
        self.assertFalse(profile._wr_due(conn, "TST001"))                                    # 개요 없음 → 30일 기다림
        old = (_dt.datetime.now() - _dt.timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S")
        conn.execute("INSERT INTO fetch_log (source,key,stock_code,fetched_at,ok,n_items,note) VALUES ('profile_wr','TST002','TST002',?,0,0,'URLError: x')", (old,))
        self.assertTrue(profile._wr_due(conn, "TST002"))                                     # 접속 오류 → 하루 뒤 다시
        self.assertFalse(sourcehealth._is_fail({"ok": 0, "note": profile.WR_NONE, "src": "profile_wr"}))
        self.assertFalse(sourcehealth._is_fail({"ok": 0, "note": None, "src": "profile_wr"}))   # 예전 메모 없는 기록
        self.assertTrue(sourcehealth._is_fail({"ok": 0, "note": "URLError: x", "src": "profile_wr"}))
        # 2026-11-28 실제 화면: DART 원문 014(XML 응답)도 '원래 없음' — 예전 기록 그대로의 문구로 확인
        old014 = '사업보고서 원문이 아님(응답: <?xml version="1.0" encoding="UTF-8" standalone="yes"?><result><status>014</status><message>파일이 존재하지 않습니다.</message></result>)'
        self.assertFalse(sourcehealth._is_fail({"ok": 0, "note": old014, "src": "profile_dart"}))
        self.assertTrue(sourcehealth._is_fail({"ok": 0, "note": "사업보고서 원문 접속 실패: URLError", "src": "profile_dart"}))
        conn.execute("DELETE FROM fetch_log WHERE source='profile_wr' AND key LIKE 'TST%'"); conn.commit()
        self.assertEqual(config.HOME_CODE, "005930")
        code = conn.execute("SELECT stock_code FROM companies ORDER BY updated_at ASC LIMIT 1").fetchone()[0]   # 가장 오래 전에 갱신된 회사
        name = conn.execute("SELECT name FROM companies WHERE stock_code=?", (code,)).fetchone()[0]
        conn.close()
        with mock.patch.object(config, "HOME_CODE", code):
            srv = ThreadingHTTPServer(("127.0.0.1", 0), server.H)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                c = http.client.HTTPConnection("127.0.0.1", srv.server_port, timeout=120)
                c.request("GET", "/"); body = c.getresponse().read().decode("utf-8"); c.close()
                self.assertIn(f"<title>{name} 재무 분석", body)                              # 최근 갱신 회사가 아니라 정한 종목
            finally:
                srv.shutdown(); srv.server_close()

    def test_dart_attrib_skips_comprehensive_line(self):
        """2026-11-28: 지배순이익은 '당기순이익의 귀속' 줄 — 같은 이름의 '총포괄손익의 귀속' 줄을 잡지 않음(지배 + 비지배 = 당기순이익인 쌍만)"""
        from analyzer.collectors import dart
        row = lambda nm, v, aid="-표준계정코드 미사용-": {"sj_div": "CIS", "account_nm": nm, "account_id": aid, "thstrm_amount": str(v)}
        L = [row("당기순이익(손실)", 3_000_000_000, "ifrs-full_ProfitLoss"), row("총포괄손익", -10_000_000_000, "ifrs-full_ComprehensiveIncome"),
             row("지배기업소유주지분", -9_700_000_000), row("비지배지분", -300_000_000),                       # 총포괄손익 귀속(먼저 나옴)
             row("지배기업 소유주에게 귀속되는 당기순이익", 5_700_000_000), row("비지배지분에 귀속되는 당기순손실", -2_700_000_000)]
        self.assertEqual(dart._find(L, "acc_ni_owner", "thstrm_amount"), 5_700_000_000)
        self.assertEqual(dart._find(L, "acc_ni_nci", "thstrm_amount"), -2_700_000_000)
        L2 = [row("당기순이익", 1e9, "ifrs-full_ProfitLoss"), row("지배기업소유주지분", 4e8), row("지배기업소유주지분", 5e8)]   # 비지배 없음, 순이익과 안 맞음
        self.assertIsNone(dart._find(L2, "acc_ni_owner", "thstrm_amount"))                                    # 못 고르면 결측(추측 금지)
        self.assertGreaterEqual(dart.PARSER_VERSION, 5)

    def test_fake077360_acceptance(self):
        """2026-11-28 수정 지시(덕산하이메탈 077360) 확인 기준을 같은 모양의 가상 회사로: 자료 충돌·ROE −44%·⑤ ✗·증권사 수 미상·
        무상증자만 보정·흑자전환 미통과·컨센 경고 둘"""
        import shutil
        from analyzer import pipeline, goodco, research, validate, upvalue
        tmp = tempfile.mkdtemp(); path = os.path.join(tmp, "t.db")
        shutil.copy(os.path.join(config.DATA_DIR, "analyzer.db"), path)
        conn, code = _make_fake077(path)
        P = config.periods(2026)
        pipeline.compute(conn, code, P); validate.run(conn, code, P)
        fv = lambda y, k: db.current_fact(conn, code, y, k)
        # 1 자료 충돌
        self.assertIsNone(fv(2023, "eps")["value"]); self.assertEqual(fv(2023, "eps")["status"], "CONFLICT")
        self.assertIsNone(fv(2023, "roe")["value"])
        # 2 ROE 직접 계산(지배순이익 줄 없음 + 비지배 없음 → 당기순이익)
        self.assertAlmostEqual(fv(2025, "roe")["value"], -44.5, delta=0.3)
        g = goodco.good6(conn, code, P)
        self.assertFalse(g["rows"]["three"]["mark"].startswith("판정 못 함"))
        # B(2026-11-28): 컨센서스 덕의 ✓는 표시하고, 실적 판정을 함께 · 관계 판정은 실적 기준
        self.assertEqual(g["rows"]["three"]["mark"], "✓(컨센 기준)"); self.assertIn("실적만으로는 ✗", g["rows"]["three"]["text"])
        self.assertFalse(g["rows"]["rel"]["mark"].startswith("실력 개선"))
        # 3 ⑤ 이자보상배율 0.37 → ✗, 숫자 표시
        self.assertEqual(g["rows"]["four"]["mark"], "✗"); self.assertIn("0.37배", g["rows"]["four"]["text"]); self.assertIn("EBITDA", g["rows"]["four"]["text"])
        # 5 거래소 수정 계수(수정주가 ÷ 당시 종가 = 0.5)로 보정: 2021 BPS 12,274 → 6,137. 시가총액은 당시 실제 종가 × 그해 주식 수
        self.assertAlmostEqual(fv(2021, "bps")["value"], 6137, delta=1); self.assertIn("주식 수 보정", fv(2021, "bps")["status_note"])
        self.assertAlmostEqual(fv(2021, "eps")["value"], 751, delta=1)
        self.assertAlmostEqual(fv(2021, "market_cap")["value"], 20000 * 21_213_373 / 1e8, delta=1)       # 당시 실제 종가 × 그해 주식 수
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM validation WHERE stock_code=? AND check_no=2 AND level='WARN' AND message LIKE '순이익/EPS%'",
                                      (code,)).fetchone()[0], 0)
        # A 흑자전환은 EPS 우상향으로 세지 않음(다른 지표는 그대로)
        self.assertFalse(upvalue.rising([-50, 100, 200, 300], "%", None, "eps")[0])
        self.assertTrue(upvalue.rising([-50, 100, 200, 300], "%", None, "revenue")[0])
        # B 컨센 경고 둘
        fl = research.consensus_flags(conn, code, P)
        self.assertTrue(any(x.startswith("영업 밖 이익 전제") for x in fl)); self.assertTrue(any(x.startswith("EPS 상향이 영업에서") for x in fl))
        # 4·C 요청서
        t = research.build(conn, code, P, "P", "테스트")
        self.assertIn("**자료 충돌**", t); self.assertIn("미상 · 원천 1/미상", t); self.assertIn("339 [281]", t)
        self.assertLess(t.index("### 생존·빚"), t.index("### 최근 실적")); self.assertGreater(t.index("### 주가"), t.index("### 최근 3개월 뉴스"))
        self.assertIn("-478억", t); self.assertIn("**143억**", t); self.assertIn("ROA(당기순이익 기준)", t)
        conn.close()

    def test_v42_parse_hybrid_and_debt_lines(self):
        """v4.2: 신종자본증권 잔액·이익분배금(자본변동표는 구성요소 줄 중 지배 합계 줄 하나만)·1년 내 만기·단기금융자산"""
        def row(sj, aid, nm, cur, prev, det="-"):
            return {"rcept_no": "20260331001900", "reprt_code": "11011", "bsns_year": "2025", "sj_div": sj, "account_id": aid,
                    "account_nm": nm, "account_detail": det, "thstrm_amount": str(cur), "frmtrm_amount": str(prev), "bfefrmtrm_amount": ""}
        own = "자본 [구성요소]|지배기업의 소유주에게 귀속되는 지분 [구성요소]"
        lst = [row("BS", "ifrs-full_Assets", "자산총계", 100, 90),
               row("BS", "ifrs-full_CashAndCashEquivalents", "현금및현금성자산", 2638, 2524),
               row("BS", "ifrs-full_CurrentFinancialAssets", "단기금융자산", 1096, 686),
               row("BS", "ifrs-full_CurrentBorrowingsAndCurrentPortionOfNoncurrentBorrowings", "단기차입금및사채", 15027, 15728),
               row("BS", "ifrs-full_LongtermBorrowings", "장기차입금및사채", 10602, 8946),
               row("BS", "-", "유동리스부채", 30, 20), row("BS", "-", "비유동리스부채", 70, 60),
               row("BS", "dart_HybridBonds", "신종자본증권", 4471, 4471),
               row("CF", "dart_InterestPaidToHybridBond", "신종자본증권이익분배금", 320, 194),
               row("SCE", "dart_InterestExpenseForHybridBond", "신종자본증권이익분배금", 313, 192, "연결재무제표 [member]"),
               row("SCE", "dart_InterestExpenseForHybridBond", "신종자본증권이익분배금", 0, 0, own + "|자본금"),
               row("SCE", "dart_InterestExpenseForHybridBond", "신종자본증권이익분배금", 313, 192, own + "|연결이익잉여금"),
               row("SCE", "dart_InterestExpenseForHybridBond", "신종자본증권이익분배금", 313, 192, own)]
        vals = {(y, k): v for (y, per, k, v, col) in dart.parse_statement({"list": lst})["values"]}
        self.assertEqual(vals[(2025, "acc_hybrid")], 4471); self.assertEqual(vals[(2025, "acc_hybrid_dist")], 313)
        self.assertEqual(vals[(2024, "acc_hybrid_dist")], 192); self.assertEqual(vals[(2025, "acc_hybrid_paid")], 320)
        self.assertEqual(vals[(2025, "acc_debt_cur")], 15027)          # 유동리스부채는 빼고
        self.assertEqual(vals[(2025, "acc_debt")], 15027 + 10602 + 100)
        self.assertEqual(vals[(2025, "acc_stfin")], 1096); self.assertEqual(vals[(2025, "acc_cash")], 2638)   # 기존 현금 규칙은 그대로

    def test_v42_shares_mcap_eps_check(self):
        """v4.2 A1·A2: 지금 시가총액은 분기말 발행 보통주 × 종가 · 신종자본증권 배당을 빼면 EPS 경고 없음, 못 빼면 원인 후보와 함께 경고"""
        import shutil
        from analyzer import pipeline, validate
        tmp = tempfile.mkdtemp()
        for hyb in (True, False):
            path = os.path.join(tmp, f"k{hyb}.db"); shutil.copy(os.path.join(config.DATA_DIR, "analyzer.db"), path)
            conn, code = _make_fakekolon(path, hybrid=hyb)
            P = config.periods(2026)
            pipeline.compute(conn, code, P); validate.run(conn, code, P)
            mc = db.current_fact(conn, code, 2026, "market_cap", "ASOF")
            self.assertAlmostEqual(mc["value"], 35200 * 29_946_032 / 1e8, delta=0.5)     # 10,541억(합병 신주 포함)
            self.assertIn("2026 Q3말", mc["status_note"]); self.assertNotIn("주의", mc["status_note"])
            w = [r["message"] for r in conn.execute("SELECT message FROM validation WHERE stock_code=? AND check_no=2 AND level='WARN' AND fiscal_year=2025", (code,))]
            if hyb:
                self.assertEqual(w, [])
            else:
                self.assertTrue(w and "원인 후보" in w[0] and "잔액 4,472억이 있는데 이익분배금을 못 읽음" in w[0] and "우선주 2,767,860주" in w[0], w)
            seg = [r["message"] for r in conn.execute("SELECT message FROM validation WHERE stock_code=? AND check_no=14", (code,))]
            self.assertTrue(any("'필름/전자재료' 12.0% → 0.0%" in m and "재분류 가능성" in m for m in seg), seg)
            self.assertTrue(any("'화학' 30.0% → 42.0%" in m for m in seg), seg)
            conn.close()

    def test_v42_factsheet_numbers(self):
        """v4.2 A5·A7·A10·최근 12개월: 명세 기대값(코오롱인더)과 같은 숫자"""
        import shutil
        from analyzer import pipeline, factsheet as fs
        tmp = tempfile.mkdtemp(); path = os.path.join(tmp, "k.db"); shutil.copy(os.path.join(config.DATA_DIR, "analyzer.db"), path)
        conn, code = _make_fakekolon(path)
        P = config.periods(2026); pipeline.compute(conn, code, P)
        c = fs.Ctx(conn, code, P)
        nd = fs.net_debt(c)
        self.assertAlmostEqual(nd["A"], 23148, delta=0.5); self.assertAlmostEqual(nd["B"], 22477, delta=0.5)
        m = fs.maturity(c)
        self.assertAlmostEqual(m["share"] * 100, 76.5, delta=0.05); self.assertAlmostEqual(m["prev"][3] * 100, 58.6, delta=0.05)
        t = fs.ttm(c)
        self.assertAlmostEqual(t["op"], 2120, delta=0.5); self.assertAlmostEqual(t["int"], 1069, delta=0.5)
        s, h = fs.shares(c), fs.hybrid(c)
        self.assertEqual(s["float_all"], 29_946_032 + 2_767_860 - 3_775); self.assertAlmostEqual(h["annual"], 313.5, delta=0.01)
        self.assertIn("2025년 자본변동표", h["annual_src"])
        cr = fs.criteria(c, s, h, t)
        self.assertIn("≥ 필요치 631억(= 2026E 컨센서스 2,600 − 3분기 누적 1,969)", cr["lines"][0]); self.assertIn("[수동 입력]", cr["lines"][0])
        self.assertIn("못 찾으면 → 보류", cr["lines"][0]); self.assertIn("보정계수 근거(앱 계산): 2026E EPS", cr["lines"][4])
        self.assertIn("19,411 ÷ (2,216 + 671 + ", cr["lines"][1])
        f26 = cr["fair"][0]
        self.assertAlmostEqual(f26["adj"], (900 - 313.5) * 1e8 / s["float_all"] * 10 * f26["f"], delta=1)
        self.assertAlmostEqual(f26["old"], 3.0 * 99000 / 10 * f26["f"], delta=1)
        # 수동 입력표가 다 차 있으면 그 값(잔액 × 표면금리)을 씀
        db.hybrid_save(conn, code, {"issue_date": "2023-06-01", "balance_eok": "2,000", "coupon_pct": "7.603%", "rcept_no": "20230601000123"})
        db.hybrid_save(conn, code, {"issue_date": "2024-03-01", "balance_eok": "2500", "coupon_pct": "6.457"})
        h2 = fs.hybrid(fs.Ctx(conn, code, P))
        self.assertAlmostEqual(h2["annual"], 2000 * 0.07603 + 2500 * 0.06457, delta=0.01); self.assertIn("수동 입력표", h2["annual_src"])
        with self.assertRaises(ValueError):
            db.hybrid_save(conn, code, {"issue_date": "2024/03/01", "balance_eok": "1"})
        with self.assertRaises(ValueError):
            db.hybrid_save(conn, code, {"balance_eok": "1", "rcept_no": "123"})
        rid = db.hybrid_list(conn, code)[1]["id"]
        self.assertEqual(db.hybrid_delete(conn, code, rid), 1); self.assertEqual(len(db.hybrid_list(conn, code)), 1)
        conn.close()

    def test_share_events_split_cancel(self):
        """A1·A2·A3·A4·A8·A11(2026-12-08): 분할·소각 공시 원문 읽기 → 기준일 뒤 주식 수 보정(계산값·경고) · EPS 줄 분할 전 표시 ·
        두 적정가 방식 20% 넘게 다르면 경고 · 장중 값 표시 · 확정 사건 목록"""
        import shutil, datetime as _d
        from analyzer import pipeline, factsheet as fs, research
        from analyzer.collectors import dart_shares as S
        split = ("<table><tr><td>1. 주식분할 내용</td><td>구분</td><td>분할전</td><td>분할후</td></tr>"
                 "<tr><td>1주당 가액 (원)</td><td>500</td><td>100</td></tr>"
                 "<tr><td>발행주식총수</td><td>보통주식(주)</td><td>9,100,000</td><td>45,500,000</td></tr>"
                 "<tr><td>종류주식(주)</td><td>-</td><td>-</td></tr>"
                 "<tr><td>2. 주식분할 일정</td><td>주주총회예정일</td><td>2026-07-16</td></tr>"
                 "<tr><td>신주의 효력발생일</td><td>2026-07-31</td></tr>"
                 "<tr><td>신주권상장예정일</td><td>2026-08-18</td></tr></table>")
        p = S.parse("split", split)
        self.assertEqual((p["ratio"], p["before"], p["after"], p["eff_date"], p["missing"]), (5.0, 9_100_000, 45_500_000, "2026-07-31", []))
        cancel = ("<table><tr><td>1. 소각할 주식의 종류와 수</td><td>보통주식(주)</td><td>900,000</td></tr>"
                  "<tr><td>종류주식(주)</td><td>-</td></tr><tr><td>2. 발행주식총수</td><td>보통주식(주)</td><td>10,000,000</td></tr>"
                  "<tr><td>3. 1주당 가액(원)</td><td>500</td></tr><tr><td>7. 소각 예정일</td><td>2026-06-08</td></tr></table>")
        p = S.parse("cancel", cancel)
        self.assertEqual((p["qty"], p["before"], p["after"], p["eff_date"]), (900_000, 10_000_000, 9_100_000, "2026-06-08"))
        self.assertEqual(S.kind_of("주식분할결정"), "split"); self.assertEqual(S.kind_of("주식소각결정"), "cancel")
        self.assertIsNone(S.kind_of("[철회]주식분할결정")); self.assertIsNone(S.kind_of("자기주식취득결정"))
        # 기준일(Q3말 2026-09-30) 뒤 소각 10만 주(10-15) → 1:5 분할(11-02) · 12-20 예정 소각은 반영 안 함
        tmp = tempfile.mkdtemp(); path = os.path.join(tmp, "k.db"); shutil.copy(os.path.join(config.DATA_DIR, "analyzer.db"), path)
        conn, code = _make_fakekolon(path)
        P = config.periods(2026); pipeline.compute(conn, code, P)
        after = (29_946_032 - 100_000) * 5
        for rc, dt_, kind, ratio, bef, aft, qty, eff in (("R1", "20261001", "cancel", None, 29_946_032, 29_846_032, 100_000, "2026-10-15"),
                                                        ("R2", "20261005", "split", 5.0, 29_846_032, after, None, "2026-11-02"),
                                                        ("R3", "20261201", "cancel", None, None, None, 50_000, "2026-12-20")):
            db.shev_add(conn, code, rc, dt_, {"split": "주식분할결정"}.get(kind, "주식소각결정"), kind)
            db.shev_set(conn, rc, {"ratio": ratio, "before": bef, "after": aft, "qty": qty, "eff_date": eff, "missing": []}, S.VERSION)
        db.add_events(conn, code, [{"rcept_no": "R9", "rcept_dt": "20261102", "title": "타법인주식및출자증권취득결정", "link": ""}], "거래소공시")
        conn.execute("UPDATE facts SET created_at='2026-12-07 10:15:00' WHERE stock_code=? AND metric='price_close' AND period='ASOF' AND is_current=1", (code,))
        conn.commit()
        c = fs.Ctx(conn, code, P, _d.date(2026, 12, 7))
        s = fs.shares(c)
        self.assertEqual(s["adj"]["common"], after); self.assertEqual(s["adj"]["treasury_common"], 0)
        self.assertIn("지금 자사주 수는 원문 확인", s["adj"]["steps"][0])
        self.assertEqual(s["float_all_fix"], after + 2_767_860)
        self.assertEqual(s["float_all"], 29_946_032 + 2_767_860 - 3_775)          # 앱 표 값은 그대로(계산값은 따로)
        self.assertTrue(any("12-20" in x and "아직 반영 안 함" in x for x in s["adj"]["pending"]))
        self.assertIn("장중 값(10:15에 받음", s["price_kind"]); self.assertIsNone(s["price_warn"])
        L = "\n".join(fs.shares_lines(s))
        self.assertIn("[경고] 주식 수 기준일", L); self.assertIn("1:5", L)
        h, t = fs.hybrid(c), fs.ttm(c)
        cr = fs.criteria(c, s, h, t)
        f27 = next(r for r in cr["fair"] if r["y"] == 2027)
        self.assertAlmostEqual(f27["adj"], (1400 - 313.5) * 1e8 / s["float_all_fix"] * 10 * f27["f"], delta=1)
        self.assertIsNotNone(f27["adj0"]); self.assertIn("앱 주식 수", f27["txt"])
        self.assertIn("[경고] 순이익÷주식 수 방식과 EPS×10 방식", f27["txt"])          # 컨센서스 EPS는 분할 전 값 → 크게 다름
        self.assertIn("분할·소각을 반영한", cr["lines"][2])
        eps = fs.eps_check_lines(c, h)[0]
        self.assertIn("(2025 사업보고서 기준 — 분할 전 주당 단위)", eps); self.assertIn("×5", eps)
        ev = fs.confirmed_events(conn, code, _d.date(2026, 12, 7))
        self.assertEqual(len(ev), 4); self.assertIn("자사주 보통주 100,000주 소각", ev[0]); self.assertIn("[예정]", ev[-1])
        self.assertTrue(any("타법인주식및출자증권취득결정" in x and "제목만" in x for x in ev))
        nd = "\n".join(fs.nd_lines(c)); self.assertIn("C의 현금", nd)
        r = research.build_v42(conn, code, P, "P", "현재가 7,500원 +81%", today=_d.date(2026, 12, 7))
        t0 = r["parts"][0]["text"]
        self.assertIn("2026-12-07 장중 값(10:15에 받음", t0); self.assertIn("[경고] 기준일 뒤 주식 수가 바뀜", t0)
        self.assertIn("### 확정 사건", t0); self.assertIn("계산은 머리말 1절 주가", t0)
        conn.close()

    def test_question_prompts(self):
        """핵심 질문 만들기·대조(2026-12-09): 입력 자료(분기 단독은 빼기 계산값) · 나무 7개 · 예시 회사 자신이면 그 예시 뺌 · 역할 모듈 '업종 질문 3개' 줄 대체"""
        import shutil, datetime as _d
        from analyzer import pipeline, research
        tmp = tempfile.mkdtemp(); path = os.path.join(tmp, "k.db"); shutil.copy(os.path.join(config.DATA_DIR, "analyzer.db"), path)
        conn, code = _make_fakekolon(path)
        P = config.periods(2026); pipeline.compute(conn, code, P)
        r = research.build_v42(conn, code, P, "P", "", today=_d.date(2026, 12, 9))
        keys = [p["key"] for p in r["parts"]]
        self.assertEqual(keys[-2:], ["q", "qcmp"])
        q = r["parts"][-2]["text"]
        self.assertIn("요청 번호: P-T20110-2026-12-09-질문", q); self.assertIn("수수료형 (결제·플랫폼·중개)", q)
        self.assertIn("부문별 영업이익: [미수집]", q); self.assertIn("3분기 누적 매출", q)
        self.assertIn("2026E: 매출", q); self.assertIn("[예시 2 · 수수료형 · 나이스정보통신]", q)
        self.assertIn("[답 C]", r["parts"][-1]["text"]); self.assertIn("채택 후보", r["parts"][-1]["text"])
        self.assertNotIn("업종 질문 3개", r["parts"][1]["text"]); self.assertIn("핵심 질문은 이 요청에서 만들지 말 것", r["parts"][1]["text"])
        old = research.QUESTION_EXAMPLES
        try:
            research.QUESTION_EXAMPLES = (old[0], (code, old[1][1]))
            q2 = research.question_parts(conn, code, P, "가상인더", "P", _d.date(2026, 12, 9))[0]["text"]
        finally:
            research.QUESTION_EXAMPLES = old
        self.assertNotIn("KIS 편입 뒤에도", q2); self.assertIn("이 회사를 시험하는 중이라", q2); self.assertIn("메디톡스", q2)
        conn.close()

    def test_v43_unified_request(self):
        """v4.3(2026-12-09 묶음 3): 통합 조사 요청 1개(A~E · 판정은 참고만) + 통합 대조 1개(답 1~3개 · 판정은 여기서만) ·
        주가는 머리말 한 번만 · 자료 2는 첫 문장만 · 정정 공시 한 줄 · 뉴스는 회사 이름이 든 것만 · 핵심 질문 규칙 N7"""
        import shutil, datetime as _d
        from analyzer import pipeline, research
        tmp = tempfile.mkdtemp(); path = os.path.join(tmp, "k.db"); shutil.copy(os.path.join(config.DATA_DIR, "analyzer.db"), path)
        conn, code = _make_fakekolon(path)
        P = config.periods(2026); pipeline.compute(conn, code, P)
        nm = conn.execute("SELECT name FROM companies WHERE stock_code=?", (code,)).fetchone()[0]
        for i, (d, t) in enumerate((("20260928", "[기재정정]사업보고서 (2024.12)"), ("20260930", "[기재정정]분기보고서 (2025.03)"),
                                     ("20261001", "주요사항보고서(자기주식취득결정)"))):
            conn.execute("INSERT INTO disclosures (stock_code, rcept_no, rcept_dt, report_nm) VALUES (?,?,?,?)", (code, f"2026{i:010d}", d, t))
        for i, t in enumerate((f"{nm}, 3분기 실적 발표", "치위생과 학생 견학", f"[특징주] {nm[:2]} {nm[2:]} 급등")):
            conn.execute("INSERT INTO news (stock_code, published, title, press, link) VALUES (?,?,?,?,?)", (code, "2026-12-01", t, "언론", f"http://x/{i}"))
        conn.commit()
        r = research.build_v43(conn, code, P, "P", "분류: 1차 분류. 현재가 7,500원. 적정가 1차 2028E 9,000원(+20%).", today=_d.date(2026, 12, 9))
        self.assertEqual([p["key"] for p in r["parts"]], ["req", "cmp43"]); self.assertEqual(r["version"], research.VERSION43)
        q, c = r["parts"][0]["text"], r["parts"][1]["text"]
        for h in ("A. 판정 입력값 원문 대조", "B. 핵심 질문", "C. 시장·일정", "D. 판정 기준은 참고만", "E. 사실 장부", "| 앱 값 |", "[나무 밖]", "[끝남]"):
            self.assertIn(h, q)
        self.assertNotIn("### 주가 (숫자를 먼저", q); self.assertNotIn("7,500원", q); self.assertIn("분류: 1차 분류.", q)
        self.assertIn("정정 공시 2건(한 줄로 묶음): 사업보고서 (2024.12), 분기보고서 (2025.03)", q)
        self.assertIn("3분기 실적 발표", q); self.assertIn("급등", q); self.assertNotIn("치위생과", q)
        self.assertIn("근거는 판정 기준 5번째 줄", q); self.assertIn("머리말 1절 주가 ×", q)
        self.assertEqual(q.count("이 값 하나만 쓸 것"), 1)
        for h in ("답 ○ 비어 있음", "답이 1개", "채택 후보", "판정은 여기서 한 번만", "[답변 3]", "후속 템플릿 시작", "볼 절"):
            self.assertIn(h, c)
        self.assertEqual(c.count("후속 템플릿 시작"), 1)
        self.assertIn("v4.3", research.VERSIONS); self.assertIn("v4.2", research.VERSIONS)
        v42 = research.build_v42(conn, code, P, "P", "", today=_d.date(2026, 12, 9))
        self.assertIn("### 주가 (숫자를 먼저", v42["parts"][0]["text"])          # v4.2는 그대로
        self.assertIn("확정 사건(주식 수·회사 범위", v42["parts"][-2]["text"]); self.assertIn("답 ○ 비어 있음", v42["parts"][-1]["text"])
        conn.close()

    def test_debt_cur_rules_and_input_checks(self):
        """E1(2026-12-09 덴티움): 유동부채 아래 이름이 그냥 '차입금'인 줄을 계정 ID·위치로 셈 · 비유동 '차입금'은 안 셈 ·
        표준코드 없는 회사는 위치로 · 이름 규칙(단기·유동)은 구역을 못 찾을 때만 · N1 입력값 점검 꼬리표"""
        from analyzer.collectors import dart as D
        def it(aid, nm, v):
            return {"sj_div": "BS", "account_id": aid, "account_nm": nm, "thstrm_amount": str(v)}
        den = [it("ifrs-full_Assets", "자산총계", 9459), it("ifrs-full_CurrentLiabilities", "유동 부채", 3148),
               it("ifrs-full_CurrentBorrowingsAndCurrentPortionOfNoncurrentBorrowings", "차입금", 2393),
               it("ifrs-full_CurrentLeaseLiabilities", "리스부채(유동)", 38), it("ifrs-full_Liabilities", "부채총계", 3902),
               it("ifrs-full_NoncurrentLiabilities", "비유동 부채", 754), it("ifrs-full_LongtermBorrowings", "차입금", 649),
               it("ifrs-full_NoncurrentLeaseLiabilities", "리스부채(비유동)", 42)]
        r = D.debt_cur_rules(den, "thstrm_amount")
        self.assertEqual((r["id"], r["pos"], r["name"], r["used"], r["section"]), (2393, 2393, 0.0, 2393, True))
        self.assertEqual(D._sum(den, "acc_debt_cur", "thstrm_amount"), 2393)
        self.assertEqual(D._sum(den, "acc_debt", "thstrm_amount"), 2393 + 38 + 649 + 42)       # 합계 규칙은 그대로
        nostd = [it("ifrs_CurrentLiabilities", "유동부채", 6696), it("-표준계정코드 미사용-", "차입금및사채", 4248),
                 it("-표준계정코드 미사용-", "기타유동부채", 101), it("ifrs_NoncurrentLiabilities", "비유동부채", 2965),
                 it("-표준계정코드 미사용-", "차입금및사채", 2586)]
        self.assertEqual(D._sum(nostd, "acc_debt_cur", "thstrm_amount"), 4248)
        old = [it("x", "단기차입금", 100), it("x", "유동성장기부채", 50), it("x", "장기차입금", 300), it("x", "유동리스부채", 9)]
        self.assertEqual(D._sum(old, "acc_debt_cur", "thstrm_amount"), 150)                 # 구역 표시가 없으면 예전 이름 규칙
        self.assertGreaterEqual(D.PARSER_VERSION, 10)
        from analyzer import factsheet as fs
        self.assertIn("입력값 불일치: 유동 차입금 0억", fs.check_tag({"state": "불일치", "bad": ["유동 차입금 0억인데 차입금 10억"], "done": []}))
        self.assertIn("보류 — 입력값 불일치", fs.check_tag({"state": "불일치", "bad": ["x"], "done": []}))
        self.assertIn("[입력값 점검 일치: a / b]", fs.check_tag({"state": "일치", "bad": [], "done": ["a", "b"]}))
        ex = fs.explain_change({"fy_common": 11_068_830, "common": 8_623_891, "fy_year": 2025, "as_of": "2026-09-30",
                                "share_events": [{"kind": "cancel", "qty": 814_980, "ratio": None, "eff_date": "2026-02-10"},
                                                 {"kind": "cancel", "qty": 1_629_959, "ratio": None, "eff_date": "2026-03-20"}]})
        self.assertTrue(ex["ok"]); self.assertIn("소각 2건", ex["text"])
        ex2 = fs.explain_change({"fy_common": 100, "common": 90, "fy_year": 2025, "as_of": "2026-09-30",
                                 "share_events": [{"kind": "cancel", "qty": 5, "ratio": None, "eff_date": "2026-02-10"}]})
        self.assertFalse(ex2["ok"]); self.assertEqual(ex2["left"], -5)

    def test_trust_daily_and_nonop(self):
        """N5(2026-12-09): 자사주 신탁 일별 취득 중 기준일 뒤 · 오늘까지만 자사주에 더함(보고서끼리 겹친 날은 한 번) ·
        N4: 최근 분기 단독 영업외손익 = 이번 누적 − 직전 누적, 기타 = 세전 − 영업 − 금융수익 + 금융원가 · 4분기 필요 지배 순이익"""
        import types
        from analyzer.collectors import dart_shares as S
        from analyzer import factsheet as fs
        ev = [{"kind": "trust", "rcept_no": "T1", "rcept_dt": "20260915", "eff_date": "2026-09-14",
               "daily": [("2026-09-25", 10_000, 0), ("2026-10-02", 20_000, 0), ("2026-10-05", 5_000, 1_000)]},
              {"kind": "trust", "rcept_no": "T2", "rcept_dt": "20261015", "eff_date": "2026-10-14",
               "daily": [("2026-10-05", 5_000, 1_000), ("2026-12-20", 9_000, 0)]}]
        r = S.adjust({"common": 1_000_000, "treasury_common": 50_000}, ev, "2026-09-30", "2026-12-09")
        self.assertEqual(r["common"], 1_000_000)
        self.assertEqual(r["treasury_common"], 50_000 + 20_000 + 4_000)      # 09-25(기준일 전)·12-20(오늘 뒤) 제외, 10-05 한 번
        self.assertIn("자사주 신탁 취득 +24,000주", r["steps"][-1])
        V = {("H1", "acc_revenue"): 1400e8, ("Q3", "acc_revenue"): 2390.08e8, ("H1", "acc_op"): 305.39e8, ("Q3", "acc_op"): 464.53e8,
             ("H1", "acc_fin_income"): 194.77e8, ("Q3", "acc_fin_income"): 97.43e8, ("H1", "acc_fin_cost"): 113.10e8,
             ("Q3", "acc_fin_cost"): 282.84e8, ("H1", "acc_pretax"): 395.74e8, ("Q3", "acc_pretax"): 282.89e8,
             ("H1", "acc_ni_owner"): 311.08e8, ("Q3", "acc_ni_owner"): 231.65e8}
        D = types.SimpleNamespace(eok=lambda y, k, per="FY": None if V.get((per, k)) is None else V[(per, k)] / 1e8,
                                  c=lambda y, m: {"net_income": 300.0}.get(m), latest_interim=lambda: "Q3")
        n = fs.nonop(types.SimpleNamespace(D=D, cy=2026))
        q = n["q3m"]
        self.assertAlmostEqual(q["acc_op"], 159.14, 2); self.assertAlmostEqual(q["acc_fin_income"], -97.34, 2)
        self.assertAlmostEqual(q["acc_fin_cost"], 169.74, 2); self.assertAlmostEqual(q["acc_ni_owner"], -79.43, 2)
        self.assertAlmostEqual(q["other"], -112.85 - 159.14 + 97.34 + 169.74, 2)
        self.assertAlmostEqual(n["need_ni"], 300.0 - 231.65, 2)
        L = fs.nonop_lines(n)
        self.assertIn("3분기 단독", L[0]); self.assertIn("4분기 필요 지배주주 순이익", L[1])
        D.c = lambda y, m: None
        self.assertIsNone(fs.nonop(types.SimpleNamespace(D=D, cy=2026))["need_ni"])     # 컨센서스 없으면 비움

    def test_bundle4_capex_rou_wavg(self):
        """A5: 유형/무형 합계 줄이 없으면 품목별 취득 줄을 더함(나이스정보통신 2025: 표준 ID는 '회원권의 취득' 0원뿐) ·
        A7: '사용권자산감가상각비 조정' 줄 · A9: XBRL 가중평균 주식 수"""
        from analyzer.collectors import dart as D
        from analyzer import value5
        cf = lambda aid, nm, v: {"sj_div": "CF", "account_id": aid, "account_nm": nm, "thstrm_amount": str(v)}
        nice = [cf("dart_PurchaseOfFixturesAndFittings", "집기비품의 취득", 3249470924), cf("dart_PurchaseOfMachinery", "기계장치의 취득", 496747750),
                cf("dart_PurchaseOfOtherIntangibleAssets", "기타의무형자산의 취득", 661700000),
                cf("-표준계정코드 미사용-", "건설중인자산(유형자산)의 취득", -480910000), cf("-표준계정코드 미사용-", "건설중인자산(무형자산)의 취득", -3371015273),
                cf("ifrs-full_PurchaseOfIntangibleAssetsClassifiedAsInvestingActivities", "회원권의 취득", 0),
                cf("dart_PurchaseOfFinancialAssetsAtAmortisedCostClassifiedAsInvestingActivities", "상각후원가측정금융자산의취득", 3660000000),
                cf("dart_ProceedsFromDisposalOfMachinery", "기계장치의 처분", 1000),
                cf("dart_AdjustmentsForDepreciationRightofuseAssets", "사용권자산감가상각비 조정", 10483699395)]
        self.assertEqual(D._val(nice, "acc_capex_ppe", "thstrm_amount"), 3249470924 + 496747750 + 480910000)
        self.assertEqual(D._val(nice, "acc_capex_int", "thstrm_amount"), 661700000 + 3371015273)
        self.assertEqual(D._val(nice, "acc_rou_dep", "thstrm_amount"), 10483699395)
        std = [cf("ifrs-full_PurchaseOfPropertyPlantAndEquipmentClassifiedAsInvestingActivities", "유형자산의 취득", -500), cf("x", "기계장치의 취득", 100)]
        self.assertEqual(D._val(std, "acc_capex_ppe", "thstrm_amount"), 500)          # 합계 줄이 있으면 그 줄(품목 줄을 또 더하지 않음)
        self.assertGreaterEqual(D.PARSER_VERSION, 12)
        xml = ('<xbrli:context id="c1"><xbrli:entity><xbrli:identifier scheme="x">1</xbrli:identifier></xbrli:entity>'
               '<xbrli:period><xbrli:startDate>2025-01-01</xbrli:startDate><xbrli:endDate>2025-12-31</xbrli:endDate></xbrli:period></xbrli:context>'
               '<ifrs-full:WeightedAverageShares contextRef="c1" unitRef="shares" decimals="0">10512345</ifrs-full:WeightedAverageShares>'
               '<ifrs-full:AdjustedWeightedAverageShares contextRef="c1" unitRef="shares" decimals="0">10600000</ifrs-full:AdjustedWeightedAverageShares>')
        self.assertEqual(value5.notes_from_xml(xml)[2025]["wavg"], 10512345)

    def test_sales_mix_from_dart_text(self):
        """N8·A10(2026-12-09): 영업부문 주석 '지역에 대한 공시'(머리 칸이 여러 줄로 묶인 표) · '주요 제품 및 서비스' 표(머리를 <td>로 적고
        금액 뒤에 비중이 붙은 칸) · 합계가 누적 매출과 다르면 쓰지 않음 · 조정·제거 열은 위 머리 칸으로 가려냄"""
        from analyzer.collectors import dart_mix as M
        geo = ("<P>지역에 대한 공시</P><TABLE><TR><TD>당분기</TD><TD>(단위 : 천원)</TD></TR></TABLE>"
               "<TABLE><THEAD><TR><TH> </TH><TH colspan='5'>지역</TH><TH rowspan='3'>지역 &nbsp;합계</TH></TR>"
               "<TR><TH> </TH><TH rowspan='2'>대한민국</TH><TH colspan='4'>외국</TH></TR>"
               "<TR><TH> </TH><TH>중국</TH><TH>아시아(기타)</TH><TH>유럽</TH><TH>기타 국가</TH></TR></THEAD>"
               "<TBODY><TR><TD>외부고객으로부터의 수익</TD><TD>43,156,443</TD><TD>111,449,798</TD><TD>43,115,203</TD>"
               "<TD>37,462,838</TD><TD>3,823,963</TD><TD>239,008,245</TD></TR></TBODY></TABLE>")
        g, why = M.geo_mix(geo, 239008244763.0)
        self.assertIsNone(why)
        self.assertEqual([i["name"] for i in g["items"]], ["대한민국", "중국", "아시아(기타)", "유럽", "기타 국가"])
        self.assertAlmostEqual(g["items"][1]["pct"], 46.63, 1)
        self.assertIsNone(M.geo_mix(geo, 300e9)[0])                          # 누적 매출과 다르면 안 씀
        self.assertIsNone(M.geo_mix(geo.replace("(단위 : 천원)", ""), 239008244763.0)[0])   # 단위를 모르면 안 씀
        adj = ("<P>지역에 대한 공시</P><P>(단위 : 천원)</P><TABLE><THEAD><TR><TH></TH><TH colspan='5'>부문의 합계</TH><TH rowspan='3'>합계</TH></TR>"
               "<TR><TH></TH><TH colspan='4'>영업부문</TH><TH rowspan='2'>조정및제거</TH></TR>"
               "<TR><TH></TH><TH>대한민국</TH><TH>베트남</TH><TH>인도네시아</TH><TH>지역 합계</TH></TR></THEAD>"
               "<TBODY><TR><TD>영업수익</TD><TD>1,021,522,807</TD><TD>135,629</TD><TD>2,148,169</TD><TD>1,023,806,605</TD>"
               "<TD>(22,196,163)</TD><TD>1,001,610,442</TD></TR></TBODY></TABLE>")
        g2, why2 = M.geo_mix(adj, 1001610442000.0)
        self.assertIsNone(why2); self.assertEqual(len(g2["items"]), 3); self.assertIn("내부거래 제거 전", g2["note"])
        prod = ("<P>2. 주요 제품 및 서비스</P><P>(단위 : 백만원)</P><TABLE><TR><TD>회사</TD><TD>매출유형</TD><TD>품 목</TD><TD>매출액* (비중)</TD></TR>"
                "<TR><TD>나이스정보통신</TD><TD>용역</TD><TD>VAN, TRS</TD><TD>295,461 (29.5%)</TD></TR>"
                "<TR><TD>나이스정보통신</TD><TD>전산</TD><TD>PG</TD><TD>559,334 (55.8%)</TD></TR>"
                "<TR><TD>기타</TD><TD>상품</TD><TD>결제단말기</TD><TD>146,816 (14.7%)</TD></TR>"
                "<TR><TD colspan='3'>합 계</TD><TD>1,001,611 (100.0%)</TD></TR></TABLE>")
        p, why3 = M.product_mix(prod, 1001610442000.0)
        self.assertIsNone(why3)
        self.assertEqual(p["items"][1]["name"], "나이스정보통신 PG"); self.assertAlmostEqual(p["items"][1]["pct"], 55.84, 1)
        self.assertIsNone(M.product_mix(prod.replace("146,816", "100,000"), 1001610442000.0)[0])   # 품목 합 ≠ 합계

    def test_market_new_series_fetched_without_wait(self):
        """시장 온도(2026-12-17): 판이 바뀌어 새 ECOS 항목이 생기면 2시간 대기 없이 바로 받는다(그 뒤엔 다시 대기)"""
        import datetime as dt
        from unittest import mock
        from analyzer import market, rates
        old = config.DATA_DIR
        config.DATA_DIR = tempfile.mkdtemp()
        try:
            now = dt.datetime(2026, 12, 17, 22, 30)
            old_e = {k: {"202610": 1.0} for k in market.SERIES if k != "tval"}
            market.save({"ecos": old_e, "ecos_at": "2026-12-17 22:08:24", "ecos_try": "2026-12-17 22:08:24",
                         "fg_at": "2026-12-17 22:08:24", "fg_try": "2026-12-17 22:08:24"})
            calls = []
            def fake(key, today=None):
                calls.append(1)
                return {k: {"202610": 1.0} for k in market.SERIES}
            with mock.patch.object(market, "fetch_ecos", fake), mock.patch.object(rates, "api_key", lambda: "k"), \
                    mock.patch.object(market, "krx_api_key", lambda: None):
                market.refresh(None, now=now)
                self.assertEqual(len(calls), 1)
                self.assertIn("tval", market.load()["ecos"])
                market.refresh(None, now=now + dt.timedelta(minutes=5))
                self.assertEqual(len(calls), 1)      # 같은 판이면 다시 2시간 대기
        finally:
            config.DATA_DIR = old

    def test_market_temperature(self):
        """시장 온도(2026-12-17): FnGuide KOSPI 줄 읽기, 자국 위치·판정, PER 계단, 지금 PBR 두 방법, 거래소 파일 검산"""
        import math
        from analyzer import market
        old = config.DATA_DIR
        config.DATA_DIR = tempfile.mkdtemp()
        try:
            sec = ('x secAnal2: {"header":[{"ID":"FY_1","NM":"2024<br />(연결)"},{"ID":"FY_0","NM":"2025<br />(연결)"}],'
                   '"data":[{"LVL":"1","NM":"삼성전자","FY_1":"0.92","FY_0":"1.87"},{"LVL":"1","NM":"KOSPI","FY_1":"0.81","FY_0":"1.30"},'
                   '{"LVL":"2","NM":"    보통주시가총액(기말)","FY_1":"18922876.80","FY_0":"33596706.79"},'
                   '{"LVL":"2","NM":"    순자산","FY_1":"23369892.00","FY_0":"25913032.31"}]}, '
                   'secAnal1: {"header":[{"ID":"FY_0","NM":"2025<br />(연결)"}],"data":[{"LVL":"1","NM":"KOSPI","FY_0":"15.45"},'
                   '{"LVL":"2","NM":"    순이익 (지배)","FY_0":"2175652.27"}]}, z')
            fy = market.parse_fg_sector(sec)
            self.assertEqual(fy[2025]["pbr"], 1.30)
            self.assertEqual(fy[2025]["equity"], 25913032.31)
            self.assertEqual(fy[2024]["pbr"], 0.81)
            self.assertNotIn("pbr", {k: v for k, v in fy[2025].items() if v == 1.87})
            snap = 'snpSector : {"header":{"VAL1":"삼성전자","VAL4":"코스피 "},"data":[{"NAME_S":"시가총액","VAL1":"1","VAL4":"41326470.95"}]}, a'
            self.assertEqual(market.parse_fg_snapshot(snap), 41326470.95)
            # 월 자료 120개월: 지수는 오르고(가격 뜨거움), PER은 바닥(가치 차가움) → 신호 엇갈림
            ms = [f"{2016 + i // 12}{i % 12 + 1:02d}" for i in range(120)]
            close = {m: round(1000 * math.exp(0.0002 * i * i), 2) for i, m in enumerate(ms)}   # 갈수록 빨리 오름(마지막 달 +4.9%)
            per = {m: 15.0 - (5 if i == 119 else 0) + (i % 7) * 0.1 for i, m in enumerate(ms)}
            dy = {m: 2.0 for m in ms}
            rate = {m: 3.0 for m in ms}
            to = {m: 20.0 + (i % 10) for i, m in enumerate(ms)}
            d = {"ecos": {"per": per, "dy": dy, "close": close, "rate": rate, "tval": to, "cap": {m: 100.0 for m in ms}},
                 "fg_years": {str(k): v for k, v in fy.items()}, "fg_daily": {"2026-12-17": 41326470.95}}
            s = market.summary(d)
            self.assertTrue(s["ok"])
            r = {x["key"]: x for x in s["rows"]}
            self.assertEqual(r["per"]["pos_all"], 0.4)              # 120개 중 가장 낮음(0 + 0.5) / 120
            self.assertGreaterEqual(s["axes"]["가격"], 80)
            self.assertLessEqual(r["per"]["score"], 20)
            self.assertEqual(s["verdict"], "신호 엇갈림")
            self.assertTrue(any("PER 계단" in n for n in s["notes"]))
            self.assertIsNone(r["pbr"]["value"])                     # 거래소 파일 전에는 PBR 위치 없음
            self.assertEqual(market.position([1] * 59, 1), None)     # 60개월 미만은 내지 않음
            p = s["pbr"]
            self.assertEqual(p["a"]["value"], round(41326470.95 / 25913032.31, 3))
            self.assertIsNone(p["b"])                                # ECOS 2025-12 종가 없음 → ② 없음
            d["ecos"]["close"]["202512"] = 4214.17
            d["ecos"]["close"]["202610"] = 5730.74
            self.assertEqual(market.pbr_now(d)["b"]["value"], round(1.30 * 5730.74 / 4214.17, 3))
            self.assertTrue(any("시장 배경 참고용" in x for x in market.prompt_lines(d)))
            # 거래소 파일(cp949): 연말 PBR이 FnGuide와 맞으면 넣고, 코스닥처럼 다르면 거부
            csv_ok = '"일자","종가","PER","선행 PER","PBR","배당수익률"\n"2025/12/30","4,214.17","17.56","-","1.31","1.30"\n"2024/12/30","2,399.49","12.66","-","0.83","2.06"\n'
            res = market.import_krx(csv_ok.encode("cp949"), "kospi.csv", d=d)
            self.assertFalse(res["ok"]); self.assertIn("ECOS", res["why"])     # 시험용 ECOS 종가와 달라 거부
            d["ecos"]["close"]["202412"] = 2399.49
            res = market.import_krx(csv_ok.encode("cp949"), "kospi.csv", d=d)
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["months"], 2)
            bad = csv_ok.replace('"1.31"', '"3.10"')
            res = market.import_krx(bad.encode("cp949"), "kosdaq.csv", d=d)
            self.assertFalse(res["ok"])
            self.assertIn("2025", res["why"])
            self.assertFalse(market.import_krx(b"a,b\n1,2\n", "x.csv", d=d)["ok"])
        finally:
            config.DATA_DIR = old

    def test_market_krx_file_long_pbr(self):
        """거래소 파일 우선(2026-12-23): ECOS 월말 종가 대조·나눠 넣기·빈 달·달 도중·이어 계산·짧으면 앱 계산"""
        from unittest import mock
        from analyzer import market
        old = config.DATA_DIR
        config.DATA_DIR = tempfile.mkdtemp()
        try:
            ms = [f"{y}{m:02d}" for y in range(2004, 2027) for m in range(1, 13)][:274]        # 2004-01~2026-10
            self.assertEqual(ms[-1], "202610")
            close = {m: 1000.0 + i for i, m in enumerate(ms)}
            d = {"ecos": {"per": {m: 10.0 for m in ms}, "close": close}, "fg_years": {}}
            def f(a, b, extra="", scale=1.0):
                L = ["일자,종가,대비,등락률,PER,선행 PER,PBR,배당수익률"]
                for i, m in enumerate(ms):
                    if a <= m <= b:
                        L += [f'{m[:4]}/{m[4:]}/15,1.00,0,0,10,-,9.99,1', f'{m[:4]}/{m[4:]}/28,"{close[m] * scale:,.2f}",0,0,10,-,{1 + i / 1000:.3f},1']
                return ("\n".join(L) + extra).encode("cp949")
            row = lambda: next(r for r in market.summary(d)["rows"] if r["key"] == "pbr")
            eq = {m: 1.5 for m in ms[-59:]}
            with mock.patch.object(market, "eq_pbr_series", return_value=eq):
                self.assertEqual(row()["n"], 59)
                r = market.import_krx(f("200401", "201212"), "a.csv", d=d)
                self.assertTrue(r["ok"], r); self.assertIn("108개월 ECOS와 맞음", r["check"][0])     # FnGuide 없이도 대조됨
                st = market.summary(d)["krx_file"]
                self.assertFalse(st["used"]); self.assertIn("이어지지 않음", st["why"]); self.assertEqual(row()["n"], 59)
                self.assertTrue(market.import_krx(f("201402", "202607", "\n2026/08/05,5.00,0,0,10,-,8.88,1"), "c.csv", d=d)["ok"])   # 마지막 달 도중
                st = market.summary(d)["krx_file"]
                self.assertFalse(st["used"]); self.assertEqual(st["gap"], 13)                       # 2013-01~2014-01 빠짐
                self.assertTrue(market.import_krx(f("201301", "201401"), "b.csv", d=d)["ok"])
                st, r = market.summary(d)["krx_file"], row()
                self.assertTrue(st["used"]); self.assertEqual((st["months"], st["until"], st["ext"]), (271, "2026-07", 3))
                self.assertEqual((r["n"], r["since"], r["asof"]), (274, "2004-01", "2026-10"))
                self.assertEqual(r["value"], round(1.270 * close["202610"] / close["202607"], 3))    # 도중 값 8.88은 쓰지 않음
                self.assertIn("2026-08부터는 계산", r["src"]); self.assertIsNotNone(r["pos_all"])
                self.assertEqual(len(d["krx"]), 272)                                                  # 달마다 하루만 보관
                bad = market.import_krx(f("201001", "201212", scale=0.5), "kosdaq.csv", d=d)
                self.assertFalse(bad["ok"]); self.assertEqual(row()["n"], 274)
            self.assertIn("엑셀", market.import_krx(b"PK\x03\x04", "x.xlsx", d=d)["why"])
            c0 = close["202610"]                                                                     # 지금 PBR: 공공데이터포털 종가와 같은 날만
            d["krx"]["2026-12-22"] = {"pbr": 1.30, "close": 900.0}
            self.assertNotEqual((market.krx_pbr_now(d) or {}).get("asof"), "2026-12-22")
            d["dg_daily"] = {"2026-10-30": {"close": c0, "cap": 1.0}, "2026-12-22": {"close": 900.0, "cap": 1.0}}
            with mock.patch.object(market, "dg_check", return_value={"ok": True, "text": ""}):
                self.assertEqual(market.krx_pbr_now(d)["value"], 1.30)
                d["dg_daily"]["2026-12-24"] = {"close": 990.0, "cap": 1.0}
                self.assertEqual(market.krx_pbr_now(d)["value"], 1.43)
                self.assertTrue(any("한국거래소): 1.43배" in x for x in market.prompt_lines(d)))
                d["dg_daily"]["2027-04-01"] = {"close": 990.0, "cap": 1.0}
                self.assertIsNone(market.krx_pbr_now(d))                                              # 3개월 넘으면 내지 않음
            del d["krx"]["2026-12-22"], d["dg_daily"]
            self.assertEqual(market.pbr_steps(d), [])
            k7 = max(k for k in d["krx"] if k.startswith("2026-07")); d["krx"][k7]["pbr"] = 1.0
            self.assertEqual(len(market.pbr_steps(d)), 1); self.assertIn("2026-07: 1.27→1.00", market.pbr_steps(d)[0])
            d["ecos"]["close"]["202611"] = 1300.0                                                     # 파일 뒤 4개월째: 잇지 않고 위치도 내지 않음
            self.assertEqual(max(market.krx_pbr_series(d)[0]), "202610")
            with mock.patch.object(market, "eq_pbr_series", return_value=eq):
                r = row()
                self.assertIsNone(r["score"]); self.assertEqual((r["asof"], r["n"]), ("2026-07", 271)); self.assertIn("새 파일", r["why"])
        finally:
            config.DATA_DIR = old

    def test_market_episodes_real_kospi(self):
        """시장 온도 2차(2026-12-17): 실제 ECOS 월말 값으로 과거 충격·호황 사건과 견주기 — 한 문장·눈금자·그 뒤 1년"""
        from analyzer import market
        f = json.load(open(os.path.join(os.path.dirname(__file__), "kospi_ecos_sample.json"), encoding="utf-8"))
        close = dict(f["close"])
        for y in range(2001, 2006):     # 2006년 앞 60개월(고점 대비 계산용) — 그 시절 코스피는 모두 2,064.85 아래라 결과가 같음
            for mo in range(1, 13):
                close[f"{y}{mo:02d}"] = 1000.0
        s = market.summary({"ecos": {"close": close, "per": f["per"], "dy": f["dy"]}})
        ep = {x["month"]: x for x in s["episodes"]}
        self.assertEqual(ep["2008-10"]["vals"]["dd5y"], -46.09)          # 1,113.06 ÷ 2,064.85 − 1
        self.assertEqual(ep["2008-10"]["fwd12"], 42.0)                    # 1,580.69 ÷ 1,113.06 − 1
        self.assertEqual(ep["2022-09"]["vals"]["dd5y"], -34.62)          # 2,155.49 ÷ 3,296.68 − 1
        self.assertIsNone(ep["2026-06"]["fwd12"])                         # 12개월 뒤 자료 아직 없음
        now = s["episodes"][-1]
        self.assertTrue(now["now"])
        self.assertEqual(now["vals"]["dd5y"], -32.39)                     # 5,730.74 ÷ 8,476.48 − 1
        r = {x["key"]: x for x in s["rulers"]}
        self.assertEqual(r["per"]["shock"], 9.74)                         # 충격 5번 PER 중간값
        self.assertEqual(r["dy"]["boom"], 1.28)
        self.assertEqual(r["dy"]["t"], 117)                               # (1.11 − 2.30) ÷ (1.28 − 2.30)
        self.assertEqual(r["ret12"]["zone"], "호황 고점 수준")
        self.assertIn("신호 엇갈림", s["headline"])
        self.assertTrue(ep["2020-03"]["near"]["dd5y"])                    # −31.6% vs 지금 −32.4%
        self.assertFalse(ep["2008-10"]["near"]["dy"])
        L = market.prompt_lines({"ecos": {"close": close, "per": f["per"], "dy": f["dy"]}})
        self.assertTrue(L[0].startswith("- 코스피 2026-10 월말"))
        self.assertLessEqual(len(L), 10)

    def test_market_datagokr(self):
        """공공데이터포털(금융위원회_지수시세정보, 2026-12-18): 받기·키 인코딩·월말 검산·오늘 기준·지금 PBR, 어긋나면 일별 값 안 씀"""
        import datetime as dt, io, json as _j
        from unittest import mock
        from analyzer import market, rates
        old = config.DATA_DIR
        config.DATA_DIR = tempfile.mkdtemp()
        try:
            months, m = [], "200501"
            while m <= "202610":
                months.append(m); m = market._add_months(m, 1)
            close = {m: 1000 + i * 10 for i, m in enumerate(months)}          # 2026-10 = 3610
            close["202606"] = 4000                                            # 5년 최고
            cap = {m: close[m] * 1e6 for m in months}                          # 천원
            e = {"close": close, "cap": cap, "tval": {m: cap[m] * 0.1 for m in months},
                 "per": {m: 10.0 for m in months}, "dy": {m: 1.5 for m in months}, "rate": {m: 3.0 for m in months}}
            def dgrows(c1030):
                rows = []
                for day, c in (("20261030", c1030), ("20261130", 3500.0), ("20261201", 3400.0), ("20261216", 3200.0)):
                    rows.append({"basDt": day, "idxNm": "코스피", "clpr": str(c), "trPrc": "100000000000", "lstgMrktTotAmt": str(c * 1e9)})
                rows.append({"basDt": "20261216", "idxNm": "코스피 200", "clpr": "999"})
                return rows
            base = {"ecos": e, "ecos_at": "2026-12-18 14:00:00", "ecos_keys": sorted(market.SERIES), "fg_at": "2026-12-18 14:00:00",
                    "fg_years": {"2025": {"pbr": 1.3, "equity": 1.0}}, "eq": {"years": {}, "at": "2026-12-18 14:00:00"}}
            seen = {}
            class R:
                def __init__(s, b): s.b = b
                def read(s): return s.b
                def __enter__(s): return s
                def __exit__(s, *a): return False
            def fake_open(req, timeout=0):
                seen["url"] = req.full_url
                body = {"response": {"header": {"resultCode": "00", "resultMsg": "NORMAL SERVICE."},
                                     "body": {"items": {"item": dgrows(3610.0)}}}}
                return R(_j.dumps(body).encode())
            market.save(dict(base))
            with mock.patch.object(market, "datagokr_key", lambda: "ab+c/d=="), mock.patch.object(market, "krx_api_key", lambda: None), \
                    mock.patch.object(market.urllib.request, "urlopen", fake_open):
                r = market.refresh(None, now=dt.datetime(2026, 12, 18, 14, 0))
                self.assertIn("serviceKey=ab%2Bc%2Fd%3D%3D&", seen["url"])       # Decoding 키는 인코딩
                self.assertIn("idxNm=%EC%BD%94%EC%8A%A4%ED%94%BC", seen["url"])
                self.assertTrue(r["datagokr"].startswith("성공 4일"), r)
                s = market.summary()
            t = s["today"]
            self.assertTrue(t["ok"], t); self.assertIn("검산 맞음", t["check"])
            self.assertAlmostEqual(t["dd5y"]["value"], (3200 / 4000 - 1) * 100, places=2)
            self.assertAlmostEqual(t["ret12"]["value"], (3200 / close["202512"] - 1) * 100, places=2)
            self.assertEqual(t["last_turn"]["month"], "2026-11")                 # ECOS(10월) 뒤 다 끝난 달
            self.assertEqual(t["mtd_turn"]["days"], 2)
            self.assertEqual(s["pbr"]["b"]["asof"], "2026-12-16")
            self.assertAlmostEqual(s["pbr"]["b"]["value"], round(1.3 * 3200 / close["202512"], 3))
            self.assertIsNone(s["datagokr"]["error"])
            lines = "\n".join(market.prompt_lines())
            self.assertIn("오늘 기준(2026-12-16", lines)
            # 월말 종가가 ECOS와 1% 어긋나면 일별 값을 쓰지 않음
            d = market.load(); d["dg_daily"]["2026-10-30"]["close"] = 3610 * 1.01; market.save(d)
            s = market.summary()
            self.assertFalse(s["today"]["ok"]); self.assertIn("검산 어긋남", s["today"]["why"])
            self.assertNotEqual((s["pbr"].get("b") or {}).get("asof"), "2026-12-16")
            # 인증 오류(XML) — 메시지에 키·주소가 섞이지 않음
            def xml_open(req, timeout=0):
                return R(b"<OpenAPI_ServiceResponse><cmmMsgHeader><returnAuthMsg>SERVICE_KEY_IS_NOT_REGISTERED_ERROR</returnAuthMsg></cmmMsgHeader></OpenAPI_ServiceResponse>")
            with mock.patch.object(market.urllib.request, "urlopen", xml_open):
                with self.assertRaises(market.DgError) as cm:
                    market.dg_fetch("SECRETKEY", "20261001")
            self.assertIn("SERVICE_KEY_IS_NOT_REGISTERED_ERROR", str(cm.exception)); self.assertNotIn("SECRETKEY", str(cm.exception))
            with mock.patch.object(market.urllib.request, "urlopen", fake_open):
                market.dg_fetch("a%2Bb", "20261001")
            self.assertIn("serviceKey=a%2Bb&", seen["url"])                     # Encoding 키는 그대로
        finally:
            config.DATA_DIR = old

    def test_market_priority_skips_krx_when_datagokr_ok(self):
        """우선순위(2026-12-18 사용자 원칙): 공공데이터포털이 정상으로 받는 동안 거래소 Open API는 부르지 않음(중복 호출 없음)"""
        import datetime as dt
        from unittest import mock
        from analyzer import market
        old = config.DATA_DIR
        config.DATA_DIR = tempfile.mkdtemp()
        try:
            market.save({"ecos_at": "2026-12-18 09:00:00", "ecos_keys": sorted(market.SERIES), "ecos": {k: {} for k in market.SERIES},
                         "fg_at": "2026-12-18 09:00:00", "dg_daily": {"2026-12-16": {"close": 1.0}}, "dg_at": "2026-12-18 14:00:00",
                         "eq": {"years": {}, "at": "2026-12-18 09:00:00"}})
            def boom(*a, **k):
                raise AssertionError("거래소 Open API 호출됨")
            with mock.patch.object(market, "krx_api_key", lambda: "k"), mock.patch.object(market, "datagokr_key", lambda: "g"), \
                    mock.patch.object(market, "krx_api_day", boom):
                r = market.refresh(None, now=dt.datetime(2026, 12, 18, 15, 0))
                self.assertNotIn("krx_api", r)
                self.assertIn("쉬는 중", market._krx_status(market.load())["note"])
        finally:
            config.DATA_DIR = old

    def test_dashboard_list_copy_buttons(self):
        """목록 복사(2026-12-18): J·K·업종별·M·P·Q·U에 버튼과 그 목록을 채우는 lcSet 호출이 짝지어 있음, I는 넣지 않음"""
        html = open(os.path.join(os.path.dirname(config.__file__), "templates", "dashboard.html"), encoding="utf-8").read()
        for k in ("J", "K", "Kind", "M", "P", "Q", "U"):
            self.assertEqual(html.count(f'class="lc-btn" data-lc="{k}"'), 1, k)
            self.assertEqual(html.count(f"lcSet('{k}',"), 1, k)
        self.assertNotIn('data-lc="I"', html)
        self.assertNotIn("조건:", html[html.index("function lcText"):html.index("async function lcCopy")])   # 어디서·종목만(12-19 요청)
        self.assertIn("`${x.name}(${x.code})`", html)

    def test_market_past_pbr_dart(self):
        """과거 PBR(2026-12-18 2차): 연말 코스피 목록(공공데이터포털) × DART 지배기업 소유주지분(연결, 없으면 별도), 3년치 한 번에,
        하루 한도, 상장폐지(고유번호 없음)는 못 찾은 곳, FnGuide 지배 순자산 ±3% 검산 통과·찾은 비율 95% 이상일 때만 월별 PBR"""
        import datetime as dt, json as _j, urllib.parse as up
        from unittest import mock
        from analyzer import market
        from analyzer.collectors import dart
        old = config.DATA_DIR
        config.DATA_DIR = tempfile.mkdtemp()
        try:
            firms = {f"11011100000{i:02d}": f"{i:06d}" for i in range(1, 21)}         # 20개 법인(코드 000001~000020)
            def listed_rows(day):
                y = day[:4]
                if y < "2013" or day[4:] not in ("1230", "1229", "1228"):
                    return []
                if dt.date(int(y), 12, int(day[6:])).weekday() >= 5:
                    return []
                rows = [{"mrktCtg": "KOSPI", "crno": c, "srtnCd": "A" + code, "corpNm": "회사" + code} for c, code in firms.items()]
                rows.append({"mrktCtg": "KOSPI", "crno": "1101110000001", "srtnCd": "A000005", "corpNm": "회사000001우"})   # 우선주(같은 법인)
                rows.append({"mrktCtg": "KOSDAQ", "crno": "9999999999999", "srtnCd": "A999990", "corpNm": "코스닥"})
                return rows
            class R:
                def __init__(s, b): s.b = b
                def read(s): return s.b
                def __enter__(s): return s
                def __exit__(s, *a): return False
            def fake_open(req, timeout=0):
                q = dict(up.parse_qsl(up.urlparse(req.full_url).query))
                items = listed_rows(q["basDt"])
                return R(_j.dumps({"response": {"header": {"resultCode": "00"}, "body": {"totalCount": len(items), "items": {"item": items} if items else ""}}}).encode())
            corp = {code: {"corp_code": "C" + code} for code in firms.values() if code != "000020"}   # 000020은 상장폐지(지금 상장 목록에 없음)
            # 상장폐지 회사: DART 전체 목록에서 이름이 같은 후보 2곳 → 법인등록번호가 같은 'D000020'만 씀(12-22)
            names = {"회사000020": ["X000099", "D000020"]}
            jur = {"X000099": "9990000000000", "D000020": "1101110000020"}
            jcalls = []
            def fake_jurir(cc):
                jcalls.append(cc); return jur.get(cc, "")
            calls = []
            def fake_dart(cc, w, fs):
                calls.append((cc, w, fs))
                n = int(cc[1:])
                if cc == "C000003" and w < 2023:   # 금융회사처럼: 2022년 보고서까지는 API에 없음
                    return {"status": "013", "list": []}
                if fs == "CFS" and n % 2:          # 홀수: 연결(지배기업 소유주지분), 짝수: 연결 없음 → 별도
                    lst = [{"bsns_year": str(w), "reprt_code": "11011", "rcept_no": "1", "sj_div": "BS", "account_id": "ifrs-full_EquityAttributableToOwnersOfParent",
                            "account_nm": "지배기업 소유주지분", "thstrm_amount": str(100 * n), "frmtrm_amount": str(90 * n), "bfefrmtrm_amount": str(80 * n)}]
                elif fs == "OFS" and not n % 2:
                    lst = [{"bsns_year": str(w), "reprt_code": "11011", "rcept_no": "1", "sj_div": "BS", "account_id": "ifrs-full_Equity",
                            "account_nm": "자본총계", "thstrm_amount": str(100 * n), "frmtrm_amount": str(90 * n), "bfefrmtrm_amount": str(80 * n)}]
                else:
                    lst = []
                return {"status": "000" if lst else "013", "list": lst}
            tot = lambda k: sum(k * int(c) for c in firms.values())          # 1~20(상장폐지 000020도 법인등록번호로 찾음)
            # FnGuide 지배 순자산(억원) — 2025: 100×Σ, 2024: 90×Σ (같게), 2023: 80×Σ
            fg = {"2025": {"equity": tot(100) / 1e8}, "2024": {"equity": tot(90) / 1e8}, "2023": {"equity": tot(80) / 1e8}}
            market.save({"fg_years": fg, "ecos": {"cap": {"202512": tot(100) * 1.5 / 1000, "202601": tot(100) * 1.6 / 1000, "202511": tot(90) * 1.2 / 1000}}})
            now = dt.datetime(2026, 12, 18, 15, 0)
            with mock.patch.object(market.urllib.request, "urlopen", fake_open), mock.patch.object(dart, "corp_list", lambda *a, **k: corp), mock.patch.object(dart, "corp_names", lambda *a, **k: names):
                msg = market.eq_work(now, "k", call=fake_dart, sleep=lambda s: None, budget=30, jurir=fake_jurir)
                self.assertIn("내일 이어서", msg)                                  # 하루 한도
                self.assertLessEqual(len(calls), 31)                                 # 별도로 다시 부르는 1번까지
                self.assertGreater(sum(market.eq_pending(market.eq_load(), now).values()), 0)   # 받는 중인 해는 '못 찾은 곳' 대신 남은 수
                market.eq_work(now + dt.timedelta(days=1), "k", call=fake_dart, sleep=lambda s: None, budget=400, jurir=fake_jurir)
            E = market.eq_load()
            ys = market.eq_years(E)
            self.assertEqual(ys["2025"]["n_list"], 20); self.assertEqual(ys["2025"]["n_hit"], 20)       # 우선주는 한 법인, 코스닥 제외, 상장폐지도 찾음
            self.assertEqual(ys["2025"]["equity"], tot(100)); self.assertEqual(ys["2023"]["equity"], tot(80))
            self.assertEqual(ys["2025"]["n_sep"], 10)                                                     # 짝수 10곳 별도
            self.assertEqual(ys["2025"]["missing"], [])
            self.assertEqual(E["corp_fix"]["000020"], "D000020")                                         # 법인등록번호가 같은 후보만
            fin = E["dart"]["000003"]                                                                     # 금융회사형: 2023년 보고서의 전기·전전기로 2022·2021
            self.assertEqual(fin["2022"][0], 270.0); self.assertEqual(fin["2021"][0], 240.0); self.assertNotIn("2020", fin)
            self.assertEqual(fin["2023"][0], 240.0)                                                       # 먼저 받은 값(2025년 보고서 전전기) 유지
            self.assertIn("회사000003", ys["2020"]["missing"])
            self.assertEqual(jcalls, ["X000099", "D000020"])                                             # 확인은 한 번만(그 뒤엔 저장값)
            self.assertTrue(any(c[0] == "D000020" for c in calls)); self.assertFalse(any(c[0] == "X000099" for c in calls))
            self.assertEqual(set(market.eq_pending(E, now).values()), {0})                                 # 다 받으면 남은 곳 0(상장폐지는 확정 '못 찾은 곳')
            self.assertIn("2013", ys)                                                                     # 마지막 창(2015 → 2013)
            n15 = [c for c in calls if c[1] == 2015]
            self.assertTrue(n15)
            ok = market.eq_check_E(E, {k: v["equity"] for k, v in fg.items()})
            self.assertTrue(ok["ok"], ok)
            ser = market.eq_pbr_series(market.load(), E)
            self.assertAlmostEqual(ser["202512"], 1.5); self.assertAlmostEqual(ser["202601"], 1.6)
            self.assertAlmostEqual(ser["202511"], round(tot(90) * 1.2 / tot(90), 3))
            # 다 받은 뒤엔 호출 없음
            n = len(calls)
            with mock.patch.object(market.urllib.request, "urlopen", fake_open), mock.patch.object(dart, "corp_list", lambda *a, **k: corp), mock.patch.object(dart, "corp_names", lambda *a, **k: names):
                market.eq_work(now + dt.timedelta(days=2), "k", call=fake_dart, sleep=lambda s: None, jurir=fake_jurir)
            self.assertEqual(len(calls), n)
            # 예전 판에서 고유번호가 없어 건너뛴 곳(창은 '부름'으로 기록됨, 확인 기록 없음)도 다시 찾음
            E = market.eq_load(); del E["corp_fix"]["000020"]
            E["dart"]["000020"] = {y: v for y, v in E["dart"]["000020"].items() if y >= "2023"}; market.eq_save(E)   # 검산 연도는 두고 그 전만 지움
            self.assertGreater(sum(market.eq_pending(market.eq_load(), now).values()), 0)
            with mock.patch.object(market.urllib.request, "urlopen", fake_open), mock.patch.object(dart, "corp_list", lambda *a, **k: corp), mock.patch.object(dart, "corp_names", lambda *a, **k: names):
                market.eq_work(now + dt.timedelta(days=2), "k", call=fake_dart, sleep=lambda s: None, jurir=fake_jurir)
            E = market.eq_load()
            self.assertEqual(E["corp_fix"]["000020"], "D000020"); self.assertIn("2022", E["dart"]["000020"]); self.assertIn("2013", E["dart"]["000020"])
            self.assertEqual(set(market.eq_pending(E, now).values()), {0})
            n = len(calls)
            # 오래된 해(2022, FnGuide 4번째 연도)만 어긋나면 그해만 빼고 씀 · 최근 3개 연도는 그대로
            fg3 = dict(fg); fg3["2022"] = {"equity": tot(100) * 9 / 1e8}
            ck = market.eq_check_E(E, {k: v["equity"] for k, v in fg3.items()})
            self.assertTrue(ck["ok"]); self.assertEqual(ck["bad"], ["2022"])
            d3 = market.load(); d3["fg_years"] = fg3; d3["ecos"]["cap"]["202206"] = 1.0; d3["ecos"]["cap"]["202306"] = 1.0
            s3 = market.eq_pbr_series(d3, E)
            self.assertNotIn("202306", s3); self.assertIn("202206", s3); self.assertIn("202512", s3)    # 2023년 1~11월(분모 2022)만 빠짐
            # 검산 어긋나면(FnGuide 2025를 10% 크게) 월별 PBR을 쓰지 않고, 더 받지도 않음
            fg2 = dict(fg); fg2["2025"] = {"equity": tot(100) * 1.1 / 1e8}
            d = market.load(); d["fg_years"] = fg2; market.save(d)
            self.assertFalse(market.eq_check_E(E)["ok"]); self.assertEqual(market.eq_pbr_series(market.load(), E), {})
            with mock.patch.object(dart, "corp_list", lambda *a, **k: corp), mock.patch.object(dart, "corp_names", lambda *a, **k: names):
                self.assertIn("더 받지 않음", market.eq_work(now + dt.timedelta(days=3), "k", call=fake_dart, sleep=lambda s: None, jurir=fake_jurir))
            self.assertEqual(len(calls), n)
        finally:
            config.DATA_DIR = old

    def test_market_krx_open_api_end(self):
        """거래소 공지: Open API는 2027-01-29까지 → 그 뒤엔 부르지 않고 '종료'로 표시"""
        import datetime as dt
        from unittest import mock
        from analyzer import market
        old = config.DATA_DIR
        config.DATA_DIR = tempfile.mkdtemp()
        try:
            market.save({"ecos_at": "2027-02-01 09:00:00", "ecos_keys": sorted(market.SERIES), "ecos": {k: {} for k in market.SERIES},
                         "fg_at": "2027-02-01 09:00:00", "krx_api": {"error": "실패: 401"}})
            def boom(*a, **k):
                raise AssertionError("종료 뒤 호출")
            with mock.patch.object(market, "krx_api_key", lambda: "k"), mock.patch.object(market, "krx_api_day", boom):
                r = market.refresh(None, now=dt.datetime(2027, 2, 1, 10, 0))
                st = market._krx_status(market.load())
            self.assertEqual(r.get("krx_api"), "종료")
            self.assertTrue(st["ended"]) ; self.assertIsNone(st["error"]); self.assertIn("서비스 종료", st["note"])
        finally:
            config.DATA_DIR = old

    def test_market_krx_open_api(self):
        """한국거래소 Open API(2026-12-17): 받은 항목 기록, PBR 없으면 종가만, 있으면 월말 PBR 채우기·FnGuide 대조"""
        import datetime as _dt
        from unittest import mock
        from analyzer import market
        now = _dt.datetime(2026, 12, 17, 9, 0)
        base = {"IDX_CLSS": "KRX", "IDX_NM": "코스피", "CLSPRC_IDX": "5,100.00", "MKTCAP": "4,100,000,000,000,000"}
        def fake_no_pbr(key, day):
            return [] if _dt.date(int(day[:4]), int(day[4:6]), int(day[6:])).weekday() >= 5 else [dict(base, BAS_DD=day), {"IDX_NM": "코스피 200"}]
        d = {"fg_years": {"2025": {"pbr": 1.30, "equity": 25913032.31}}, "ecos": {"close": {"202512": 4214.17}}}
        with mock.patch.object(market, "krx_api_day", fake_no_pbr):
            msg = market.refresh_krx_api(d, "k", now)
        self.assertIn("PBR 없음", msg)
        self.assertFalse(d["krx_api"]["has_pbr"])
        self.assertIn("CLSPRC_IDX", d["krx_api"]["fields"])
        self.assertNotIn("krx", d)
        b = market.pbr_now(d)["b"]                                          # ② 지금 PBR은 Open API 일별 종가 기준
        self.assertEqual(b["value"], round(1.30 * 5100 / 4214.17, 3))
        self.assertEqual(b["asof"], "2026-12-17")
        def fake_pbr(key, day):
            r = fake_no_pbr(key, day)
            if r:
                r[0]["PBR"] = "1.29" if day.startswith("2025") else "0.95"
            return r
        with mock.patch.object(market, "krx_api_day", fake_pbr), mock.patch.object(market, "KRX_BACKFILL_FROM", "202501"):
            msg = market.refresh_krx_api(d, "k", now)
        self.assertIn("채움", msg)
        self.assertEqual(len(d["krx"]), 23)                                  # 2025-01 ~ 2026-11 월말(이번 달은 아직 안 끝남)
        self.assertEqual(d["krx"]["2025-12-31"]["pbr"], 1.29)
        def fake_bad(key, day):
            r = fake_no_pbr(key, day)
            if r:
                r[0]["PBR"] = "3.10"
            return r
        d2 = {"fg_years": {"2025": {"pbr": 1.30, "equity": 1}}}
        with mock.patch.object(market, "krx_api_day", fake_bad), mock.patch.object(market, "KRX_BACKFILL_FROM", "202512"):
            msg = market.refresh_krx_api(d2, "k", now)
        self.assertIn("멈춤", msg)
        self.assertNotIn("krx", d2)

    def test_source_diagnose_kiwoom_8050_and_ssl(self):
        """2026-12-10: 키움 8050이 성공과 섞이면 'IP가 번갈아 바뀜', 어느 시각부터 계속이면 'IP가 바뀜' · 인증서 오류 시각에 다른 출처가 정상이면 그 사이트 쪽"""
        import datetime as _dt
        from analyzer import sourcehealth as SH
        e = "단말기 인증에 실패했습니다 (8050): IP가 등록되지 않았습니다"
        mixed = [{"ok": 1, "note": None, "fetched_at": "2026-12-10 01:00:00"}, {"ok": 0, "note": e, "fetched_at": "2026-12-10 02:00:00"},
                 {"ok": 1, "note": None, "fetched_at": "2026-12-10 03:00:00"}, {"ok": 0, "note": e, "fetched_at": "2026-12-10 04:00:00"}]
        d = SH.diagnose(mixed, _dt.datetime(2026, 12, 10, 6))
        self.assertIn("키움 8050(IP 미등록으로 거절) 2건", d[0]); self.assertIn("섞여 있음", d[1]); self.assertIn("IPv6", d[1])
        d2 = SH.diagnose(mixed + [{"ok": 1, "note": None, "fetched_at": "2026-12-10 05:00:00"}], _dt.datetime(2026, 12, 10, 6))
        self.assertTrue(any("지금 수집하는 장소의 IP는 등록돼 있음" in x for x in d2))
        self.assertEqual(SH._sig("HTTP 요청 실패 (500): API 응답이 JSON 형식이 아닙니다."), "응답이 JSON이 아님(서버 점검·일시 오류 가능)")
        cont = [{"ok": 1, "note": None, "fetched_at": "2026-12-10 01:00:00"}, {"ok": 0, "note": e, "fetched_at": "2026-12-10 02:00:00"},
                {"ok": 0, "note": e, "fetched_at": "2026-12-10 04:00:00"}]
        self.assertIn("부터 계속 8050", SH.diagnose(cont, _dt.datetime(2026, 12, 10, 6))[-1])
        tmp = tempfile.mkdtemp(); conn = db.connect(os.path.join(tmp, "s.db"))
        ins = "INSERT INTO fetch_log (source,key,stock_code,fetched_at,ok,n_items,note) VALUES (?,?,?,?,?,?,?)"
        conn.execute(ins, ("canary", "WiseReport 컨센서스", "005930", "2026-12-10 04:50:00", 0, 0,
                           "ConsensusUnavailable: WiseReport 접속 실패: <urlopen error [SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: self-signed certificate in certificate chain"))
        conn.execute(ins, ("dart_report", "x", "000020", "2026-12-10 04:55:00", 1, 3, None))
        conn.commit()
        row = next(r for r in SH.status(conn, _dt.datetime(2026, 12, 10, 6, 27))["rows"] if r["name"] == "WiseReport 컨센서스")
        self.assertTrue(any("이 사이트 쪽" in x and "DART 재무제표 성공 1" in x for x in row["diag"]))
        self.assertNotIn("_recs", row)

    def test_news_google_429_is_throttle_not_breakage(self):
        """구글 뉴스 HTTP 429 = 일시 차단: 쉬는 동안 요청 안 보냄 · 출처 경보 대신 '일시 차단' 표시 · 3일 넘게 성공이 없으면 그때 경보"""
        import datetime as _dt, io, urllib.error
        from unittest import mock
        from analyzer import sourcehealth
        from analyzer.collectors import news
        news._GOOGLE["pause_until"] = None
        pt = mock.patch.object(news, "_pause_path", lambda p=os.path.join(tempfile.mkdtemp(), "g.json"): p); pt.start(); self.addCleanup(pt.stop)
        err = urllib.error.HTTPError("https://news.google.com/rss/search?q=x", 429, "Too Many Requests", {"Retry-After": "120"}, io.BytesIO(b""))
        calls = []
        def boom(*a, **k):
            calls.append(1); raise err
        with mock.patch("urllib.request.urlopen", boom):
            with self.assertRaises(news.NewsRateLimited) as cm:
                news.google("삼성전자", _dt.date.today() - _dt.timedelta(days=3))
            self.assertIn("일시 차단", str(cm.exception)); self.assertIsNotNone(news.google_paused())
            with self.assertRaises(news.NewsRateLimited):
                news.google("팬오션", _dt.date.today() - _dt.timedelta(days=3))
        self.assertEqual(len(calls), 1)                      # 쉬는 동안은 요청을 보내지 않음
        news._GOOGLE["pause_until"] = None
        tmp = tempfile.mkdtemp(); conn = db.connect(os.path.join(tmp, "s.db"))
        now = _dt.datetime(2026, 12, 7, 12, 0)
        ins = "INSERT INTO fetch_log (source,key,stock_code,fetched_at,ok,n_items,note) VALUES (?,?,?,?,?,?,?)"
        conn.execute(ins, ("canary", "뉴스", "005930", "2026-12-07 11:00:00", 0, 0, "NewsUnavailable: 구글: " + str(cm.exception)))
        conn.execute(ins, ("news", "000020", "000020", "2026-12-06 10:00:00", 1, 5, None))
        st = sourcehealth.status(conn, now)
        row = next(r for r in st["rows"] if r["name"] == "뉴스")
        self.assertIsNone(row["alarm"]); self.assertIn("일시 차단", row["throttled"])
        conn.execute("DELETE FROM fetch_log WHERE source='news'")
        conn.execute(ins, ("news", "000020", "000020", "2026-12-03 10:00:00", 0, 0, "구글: " + str(cm.exception)))
        row = next(r for r in sourcehealth.status(conn, now)["rows"] if r["name"] == "뉴스")
        self.assertIn("3일 넘게", row["alarm"])
        conn.close()

    def test_news_pause_and_kst_date(self):
        """429에 Retry-After가 없으면 30분(예전 1분) · 다른 프로그램도 파일로 함께 쉼 · 구글 날짜는 한국 날짜 · 중간까지 받은 기사 보존"""
        import datetime as _dt, io, urllib.error
        from unittest import mock
        from analyzer.collectors import news
        with tempfile.TemporaryDirectory() as d, mock.patch.object(config, "DATA_DIR", d), mock.patch.dict(news._GOOGLE, {"pause_until": None, "last": 0.0}), \
                mock.patch.object(news.time, "sleep", lambda s: None):
            rss = ("<rss><channel><item><title>가 증설 - 언론</title><link>l</link><pubDate>Sun, 27 Dec 2026 17:00:00 GMT</pubDate>"
                   "<source>언론</source></item></channel></rss>")
            n = []
            def opener(req, timeout=30):
                n.append(1)
                if len(n) > 1:
                    raise urllib.error.HTTPError(req.full_url, 429, "x", {}, io.BytesIO(b""))
                return mock.MagicMock(__enter__=lambda s: mock.MagicMock(read=lambda: rss.encode()), __exit__=lambda *a: False)
            with mock.patch("urllib.request.urlopen", opener):
                with self.assertRaises(news.NewsRateLimited) as cm:
                    news.google("가", _dt.date(2026, 11, 1), _dt.date(2026, 12, 28))
            self.assertEqual([x["published"] for x in cm.exception.items], ["2026-12-28"])
            left = (news.google_paused() - _dt.datetime.now()).total_seconds()
            self.assertTrue(29 * 60 < left <= 30 * 60, left)
            news._GOOGLE["pause_until"] = None
            self.assertIsNotNone(news.google_paused())                      # 다시 켜도 파일로 이어서 쉼

    def test_news_collect_resume_zero_and_gap(self):
        import datetime as _dt
        from unittest import mock
        from analyzer import collectlock, segments
        from analyzer.collectors import news
        day = lambda k: (_dt.date.today() - _dt.timedelta(days=k)).isoformat()
        with tempfile.TemporaryDirectory() as d, mock.patch.object(config, "DATA_DIR", d), mock.patch.dict(news._GOOGLE, {"pause_until": None}), \
                mock.patch.object(news, "naver_key", lambda: None), \
                mock.patch.object(segments, "groups", lambda c, code: (None, [{"keywords": ["제지", "펄프"]}], None)):
            conn = db.connect(os.path.join(d, "t.db")); db.ensure_company(conn, "000010", "가")
            due = lambda: collectlock.company_status(conn)["000010"]["due"]
            # 10일 전에 마지막으로 다 받음, 그 뒤 다른 검색(노드)이 넣은 어제 기사 → 시작 날짜는 어제가 아니라 17일 전
            conn.execute("INSERT INTO fetch_log(source,key,stock_code,fetched_at,ok,n_items) VALUES ('news','000010','000010',?,1,3)", (day(10) + " 09:00:00",))
            db.add_news(conn, "000010", [{"published": day(1), "title": "노드 기사"}], "구글 뉴스 RSS(노드 조사)", "가 공장")
            calls = []
            def fake(q, since, until=None):
                calls.append((q, since.isoformat()))
                if q == "가 펄프" and len(calls) == 3:
                    news._set_pause(_dt.datetime.now() + _dt.timedelta(minutes=30))
                    raise news.NewsRateLimited("일시 차단")
                return 1, []
            with mock.patch.object(news, "google", fake):
                self.assertIn("뉴스", due())
                self.assertEqual(pipeline.collect_news(conn, "000010", pipeline.Stats()), "paused")
                self.assertEqual(calls[0], ("가", day(17)))
                self.assertIn("뉴스", due())                                  # 다 받지 못했으니 갱신 필요 그대로
                n_log = conn.execute("SELECT COUNT(*) FROM fetch_log").fetchone()[0]
                self.assertEqual(pipeline.collect_news(conn, "000010", pipeline.Stats()), "paused")
                self.assertEqual((len(calls), conn.execute("SELECT COUNT(*) FROM fetch_log").fetchone()[0]), (3, n_log))   # 쉬는 동안 안 부르고 실패로도 안 셈
                os.remove(news._pause_path()); news._GOOGLE["pause_until"] = None
                self.assertEqual(pipeline.collect_news(conn, "000010", pipeline.Stats()), "ok")
                self.assertEqual([c[0] for c in calls[3:]], ["가 펄프"])         # 남은 검색어만
                self.assertNotIn("뉴스", due())                               # 새 기사 0건이어도 확인한 것으로
                self.assertEqual(pipeline.collect_news(conn, "000010", pipeline.Stats()), "fresh")
                with mock.patch.object(db, "FORCE", {"news"}):
                    self.assertEqual(pipeline.collect_news(conn, "000010", pipeline.Stats()), "ok")
                self.assertEqual(len(calls), 7)                               # 직접 다시 받기는 검색어 모두
            # 예전에 하루 전 날짜로 저장된 구글 기사는 다시 넣지 않음
            db.add_news(conn, "000010", [{"published": day(3), "title": "같은 기사"}], "구글 뉴스 RSS", "가")
            self.assertEqual(db.add_news(conn, "000010", [{"published": day(2), "title": "같은 기사"}], "구글 뉴스 RSS", "가"), 0)
            conn.close()

    def test_news_catchup_round(self):
        """6시간 안에 다녀온 회사도 뉴스만 이어 받음 · 막히면 멈추고 이유 표시 · 컨센서스는 그대로 기다림"""
        import datetime as _dt
        from unittest import mock
        from analyzer import server, collectlock
        from analyzer.collectors import news
        with tempfile.TemporaryDirectory() as d, mock.patch.object(config, "DATA_DIR", d), mock.patch.dict(news._GOOGLE, {"pause_until": None}), \
                mock.patch.object(news, "naver_key", lambda: None):
            path = os.path.join(d, "t.db"); real = db.connect; conn = real(path)
            for c in ("111111", "222222", "333333", "444444"):
                db.ensure_company(conn, c, c)
                db.log_fetch(conn, "dart_disclosures", c, c, True, 1)
                if c != "444444":
                    db.log_fetch(conn, "consensus", c, c, True, 1)
                collectlock.mark_done(conn, c, "t")
            db.log_fetch(conn, "news", "333333", "333333", False, 0, "구글: 시간 초과")       # 막힘이 아닌 실패 → 6시간 뒤
            seen = []
            def fake(c2, code, stats):
                seen.append(code)
                if len(seen) == 2:
                    news._set_pause(_dt.datetime.now() + _dt.timedelta(minutes=30))
                    db.log_fetch(c2, "news", code, code, False, 0, "일시 차단"); return "paused"
                db.log_fetch(c2, "news", code, code, True, 1); return "ok"
            analyze = mock.Mock()
            server.COLLECTOR.clear(); server.COLLECTOR.update(state="시작 전")
            with mock.patch.object(db, "connect", lambda p=None, timeout=30: real(path)), mock.patch.object(server.pipeline, "collect_news", fake), \
                    mock.patch.object(server.pipeline, "analyze", analyze):
                self.assertEqual(server.collector_round(), 1)
                self.assertEqual(len(seen), 2)
                self.assertIn("뉴스 3곳 남음: 구글이 요청이 많다며", server.COLLECTOR["why"])
                self.assertIn("공시·컨센서스 1곳", server.COLLECTOR["why"])
                self.assertEqual(server.collector_round(), 0); self.assertEqual(len(seen), 2)       # 쉬는 동안
                os.remove(news._pause_path()); news._GOOGLE["pause_until"] = None
                self.assertEqual(server.collector_round(), 2)                                       # 풀리면 남은 곳
                self.assertNotIn("333333", seen); self.assertIn("받기 실패", server.COLLECTOR["why"])
                self.assertIsNone(collectlock.status())
            analyze.assert_not_called(); conn.close()

    def test_validate_metric_label(self):
        """검증 문구에 내부 이름(acc_op) 대신 사람이 읽는 이름"""
        from analyzer import validate
        self.assertEqual(validate.metric_label("acc_op"), "영업이익")
        self.assertNotIn("acc_", validate.metric_label("acc_pretax")); self.assertNotIn("acc_", validate.metric_label("acc_revenue"))
        self.assertEqual(validate.metric_label("없는이름"), "없는이름")

    def test_v42_review_fixes(self):
        """AI 대조 검토 반영(2026-12-08): 컨센서스 3개월 변화가 판정 기준 줄과 '컨센서스 변화' 절에서 같은 값 · 판정 연도 내년 고정 ·
        최저 추정 빈칸이면 보류 · 현금이자 보상배율 이름 · 잉여현금 두 줄 · 두 적정가 방식 차이"""
        import shutil, datetime as _dt
        from analyzer import research
        tmp = tempfile.mkdtemp(); path = os.path.join(tmp, "k.db"); shutil.copy(os.path.join(config.DATA_DIR, "analyzer.db"), path)
        conn, code = _make_fakekolon(path)
        P = config.periods(2026); pipeline.compute(conn, code, P)
        for d, v in [("2026-08-29", 2780), ("2026-09-30", 2700), ("2026-11-28", 2600), ("2026-12-03", 2453)]:
            conn.execute("INSERT INTO consensus_history (stock_code,target_year,metric,value,as_of,provider) VALUES (?,?,?,?,?,?)",
                         (code, 2026, "op_income", v, d, "WR"))
        t = research.build_v42(conn, code, P, "P", "x", _dt.date(2026, 12, 8))["parts"][0]["text"]
        self.assertIn("3개월 전 2,700(2026-09-30) -9.1%", t); self.assertIn("영업이익 2026E -9.1%", t)
        self.assertIn("**2027E -22%**(판정 연도 = 내년 2027E로 고정) · 참고만: 2026E -58%", t)
        self.assertIn("'보류'로 적을 것", t); self.assertIn("현금이자 보상배율(영업이익 ÷ 현금흐름표 이자 지급액)", t)
        self.assertIn("설비 기준(영업현금흐름 − 유형자산 취득) 1,600억", t); self.assertIn("두 방식 차이", t)
        conn.close()

    def test_hybrid_doc_parse(self):
        """신종자본증권 발행 공시 원문(DART 표) → 회차·권면·금리·만기·스텝업·콜·납입일·상환 대상. 정정 공시는 본문(마지막 줄)을 씀"""
        from analyzer.collectors import dart_hybrid as H
        x = H.parse(_hy_doc("71", 200_000_000_000, "6.121", "2056년 09월 18일", "2029년 9월 18일", "2026년 09월 18일",
                            "발행 금액은 당사가 발행한 제64회 사모 신종자본증권 2,000억원(금리 7.603%) 중도상환에 사용될 예정입니다."))
        self.assertEqual((x["round"], x["face_won"], x["coupon"]), ("71", 200_000_000_000, 6.121))
        self.assertEqual((x["maturity"], x["stepup"], x["pay_date"]), ("2056-09-18", "2029-09-18", "2026-09-18"))
        self.assertEqual((x["call_years"], x["call_date"]), (3, "2029-09-18")); self.assertIn("납입일 + 3년", x["call_basis"])
        self.assertEqual(x["redeems"], ["64"]); self.assertEqual(x["missing"], [])
        c = H.parse(_hy_doc("66", 250_000_000_000, "6.457", "2054년 09월 06일", "2027년 9월 6일", "2024년 09월 06일",
                            "발행금액 2,500억원은 채무상환자금으로 사용 예정입니다.", correction=True))
        self.assertEqual((c["round"], c["coupon"], c["redeems"]), ("66", 6.457, []))
        e = H.parse("<TABLE><TR><TD>1. 사채의 종류</TD><TD>회차</TD><TD>9</TD></TR></TABLE>")
        self.assertIn("표면이자율", e["missing"]); self.assertIsNone(e["coupon"])

    def test_hybrid_outstanding(self):
        """잔액 대조: 상환 공시 반영 · 맞는 조합이 하나뿐일 때만 잔액 대조 상환 · 안 맞으면 연 배당을 내지 않음 · 스텝업 지나면 계산 안 함"""
        from analyzer.collectors import dart_hybrid as H
        i64 = {"rcept_no": "20230918000241", "round": "64", "face_won": 2e11, "coupon": 7.603, "pay_date": "2023-09-19", "maturity": "2053-09-19",
               "stepup": "2026-09-19", "call_date": "2026-09-19", "redeems": []}
        i66 = {"rcept_no": "20240905000261", "round": "66", "face_won": 2.5e11, "coupon": 6.457, "pay_date": "2024-09-06", "maturity": "2054-09-06",
               "stepup": "2027-09-06", "call_date": "2027-09-06", "redeems": []}
        i71 = {"rcept_no": "20260917000235", "round": "71", "face_won": 2e11, "coupon": 6.121, "pay_date": "2026-09-18", "maturity": "2056-09-18",
               "stepup": "2029-09-18", "call_date": "2029-09-18", "redeems": ["64"]}
        r = H.outstanding([i64, i66, i71], 4478, "2026-09-30", "2026-12-07")
        self.assertTrue(r["ok"]); self.assertAlmostEqual(r["annual"], 2500 * 0.06457 + 2000 * 0.06121, delta=0.001)
        self.assertEqual({x["round"]: x["status"] for x in r["rows"]}, {"64": "상환", "66": "남음", "71": "남음"})
        r = H.outstanding([i64, i66, dict(i71, redeems=[])], 4478, "2026-09-30", "2026-12-07")   # 상환 문구가 없으면 잔액 대조로
        self.assertTrue(r["ok"]); self.assertEqual(r["rows"][0]["status"], "상환(잔액 대조)")
        r = H.outstanding([i64, i66, i71], 9000, "2026-09-30", "2026-12-07")
        self.assertFalse(r["ok"]); self.assertIsNone(r["annual"]); self.assertIn("원문 확인 필요", r["note"])
        r = H.outstanding([i66], 2490, "2027-12-31", "2027-12-31")
        self.assertIsNone(r["annual"]); self.assertIn("스텝업", r["annual_note"]); self.assertTrue(r["rows"][0]["stepped"])

    def test_hybrid_auto_in_factsheet(self):
        """자동 읽은 회차가 재무상태표와 맞으면 연 배당에 씀(자본변동표 실제값보다 앞섬) · 수동 입력이 다 차 있으면 수동이 앞섬"""
        import shutil
        from analyzer import factsheet as fs
        from analyzer.collectors import dart_hybrid as H
        tmp = tempfile.mkdtemp(); path = os.path.join(tmp, "k.db"); shutil.copy(os.path.join(config.DATA_DIR, "analyzer.db"), path)
        conn, code = _make_fakekolon(path)
        P = config.periods(2026); pipeline.compute(conn, code, P)
        docs = {"20230918000241": _hy_doc("64", 2e11, "7.603", "2053년 09월 19일", "2026년 9월 19일", "2023년 09월 19일", "시설자금 및 채무상환자금"),
                "20240905000261": _hy_doc("66", 2.5e11, "6.457", "2054년 09월 06일", "2027년 9월 6일", "2024년 09월 06일", "채무상환자금"),
                "20260917000235": _hy_doc("71", 2e11, "6.121", "2056년 09월 18일", "2029년 9월 18일", "2026년 09월 18일",
                                          "제64회 사모 신종자본증권 2,000억원(금리 7.603%) 중도상환에 사용될 예정입니다.")}
        for rc, xml in docs.items():
            db.hyiss_add(conn, code, rc, rc[:8], "주요사항보고서(자본으로인정되는채무증권발행결정)")
            db.hyiss_set(conn, rc, H.parse(xml), H.VERSION)
        db.hyiss_add(conn, code, "20990101000001", "20990101", "주요사항보고서(자본으로인정되는채무증권발행결정)")   # 원문 못 받은 공시
        h = fs.hybrid(fs.Ctx(conn, code, P))
        self.assertAlmostEqual(h["annual"], 283.845, delta=0.001); self.assertIn("자동", h["annual_src"])
        txt = "\n".join(fs.hybrid_lines(h, conn, code))
        self.assertIn("| 제71회 | 2026-09-18 | 2,000 | 6.121% |", txt); self.assertIn("제64회 상환", txt)
        self.assertIn("대조 일치", txt); self.assertIn("읽지 못한 발행 공시", txt)
        cr = fs.criteria(fs.Ctx(conn, code, P))
        db.hybrid_save(conn, code, {"issue_date": "2024-09-06", "balance_eok": "2500", "coupon_pct": "6.457"})
        h2 = fs.hybrid(fs.Ctx(conn, code, P))
        self.assertAlmostEqual(h2["annual"], 161.425, delta=0.001); self.assertIn("수동 입력표", h2["annual_src"])
        self.assertTrue(cr["lines"])
        conn.close()

    def test_prompt_validation_news_segments(self):
        """요청문: 검증 경고는 실행 시각과 상관없이 전부(연도 포함) · 도박 광고 뉴스 제외 · 사업부 0.0% 경고"""
        import shutil
        from analyzer import research, factsheet as fs
        tmp = tempfile.mkdtemp(); path = os.path.join(tmp, "k.db"); shutil.copy(os.path.join(config.DATA_DIR, "analyzer.db"), path)
        conn, code = _make_fakekolon(path)
        conn.execute("DELETE FROM validation WHERE stock_code=?", (code,))
        ins = "INSERT INTO validation (stock_code,run_at,check_no,check_name,fiscal_year,metric,level,message) VALUES (?,?,?,?,?,?,?,?)"
        conn.execute(ins, (code, "2026-12-07 10:00:00", 2, "EPS 대조", 2024, "eps", "WARN", "차이 5%"))
        conn.execute(ins, (code, "2026-12-07 10:00:05", 11, "가치평가 입력", None, "x", "WARN", "입력 확인"))
        va = research._validation(conn, code)
        self.assertTrue(any("EPS 대조 2024: 차이 5%" in x for x in va)); self.assertTrue(any("가치평가 입력: 입력 확인" in x for x in va))
        conn.execute("INSERT INTO news (stock_code, published, title, press) VALUES (?,?,?,?)", (code, "2026-12-01", "온라인카지노 추천 www.x.com", ""))
        conn.execute("INSERT INTO news (stock_code, published, title, press) VALUES (?,?,?,?)", (code, "2026-12-02", "코오롱인더 아라미드 증설", "언론"))
        nw = "\n".join(research._news(conn, code, "2026-11-01"))
        self.assertIn("아라미드", nw); self.assertNotIn("카지노", nw)
        from analyzer import segments
        orig = segments.mix_history
        try:
            segments.mix_history = lambda c, k: [{"as_of": "2025-12-31", "name": "필름/전자재료군", "pct": 6.0},
                                                 {"as_of": "2026-06-30", "name": "필름/전자재료군", "pct": 0.0},
                                                 {"as_of": "2026-06-30", "name": "산업자재군", "pct": 49.0},
                                                 {"as_of": "2026-09-30", "name": "필름/전자재료군", "pct": 0.0},
                                                 {"as_of": "2026-09-30", "name": "산업자재군", "pct": 50.0}]
            j = fs.segment_jumps(conn, code)
        finally:
            segments.mix_history = orig
        self.assertEqual(len(j), 1); self.assertIn("'필름/전자재료군' 0.0%(2026-09-30) — 예전 2025-12-31 6.0%", j[0])
        try:   # 이름만 바뀐 줄(덴티움 2026-12-22): 사라짐·새로 생김 3줄 대신 '이름만 바뀐 것으로 보임' 2줄
            segments.mix_history = lambda c, k: [{"as_of": "2026-06-30", "name": "제품", "pct": 87.2}, {"as_of": "2026-06-30", "name": "상품", "pct": 8.9},
                                                 {"as_of": "2026-09-30", "name": "제품(치과용 임플란트와 장비)", "pct": 87.8},
                                                 {"as_of": "2026-09-30", "name": "상품(치과용합성골, 크라운)", "pct": 9.0}]
            j = fs.segment_jumps(conn, code)
        finally:
            segments.mix_history = orig
        self.assertEqual(len(j), 2, j); self.assertTrue(all("이름만 바뀐 것으로 보임" in x for x in j))
        self.assertFalse(any("사라짐" in x or "새로 생김" in x for x in j))
        import datetime as _d
        # 장 마감 전 평일: 직전 평일 종가면 '주가 기준일 다름' 경고를 내지 않음(월요일 오전엔 금요일 종가)
        T = _d.date(2026, 12, 22)
        self.assertTrue(fs._latest_close("2026-12-21", T, _d.datetime(2026, 12, 22, 13, 20)))
        self.assertFalse(fs._latest_close("2026-12-21", T, _d.datetime(2026, 12, 22, 16, 0)))
        self.assertTrue(fs._latest_close("2026-12-18", _d.date(2026, 12, 21), _d.datetime(2026, 12, 21, 10, 0)))
        self.assertFalse(fs._latest_close("2026-12-17", _d.date(2026, 12, 21), _d.datetime(2026, 12, 21, 10, 0)))
        conn.close()

    def test_v42_prompt_parts_and_v41_kept(self):
        """v4.2: 역할 3개·대조·후속(템플릿 문구 그대로, 앱이 채운 숫자) · v4.1은 기존 그대로 · DB는 읽기만"""
        import shutil
        from analyzer import pipeline, research
        tmp = tempfile.mkdtemp(); path = os.path.join(tmp, "k.db"); shutil.copy(os.path.join(config.DATA_DIR, "analyzer.db"), path)
        conn, code = _make_fakekolon(path)
        P = config.periods(2026); pipeline.compute(conn, code, P)
        n0 = conn.execute("SELECT COUNT(*) FROM facts").fetchone()[0]
        r = research.build_v42(conn, code, P, "P", "이유 한 줄", __import__("datetime").date(2026, 12, 7))
        self.assertEqual([p["key"] for p in r["parts"]], ["num", "biz", "mkt", "cmp", "fol", "q", "qcmp"])
        for p, tag, role in zip(r["parts"][:3], ("숫자검증", "사업산업", "시장일정"), ("숫자 검증", "사업·산업", "시장·일정")):
            t = p["text"]
            self.assertIn(f"요청 번호: P-{code}-2026-12-07-{tag} · 조사양식 v4.2", t)
            self.assertIn(f"───── 역할 모듈: {role} ─────", t)
            self.assertIn("- 주가: 2026-12-07 종가 35,200원", t)
            self.assertIn("- 주식 수: 보통주 29,946,032주 · 우선주 2,767,860주 · 자사주 3,775(보통 3,775 · 우선 0)주 (2026 Q3말(2026-09-30) · DART 주식의 총수 현황)", t)
            self.assertIn("- 순차입금: A(현금성자산 차감) 23,148억 / B(단기금융자산까지 차감) 22,477억", t)
            self.assertIn("- 신종자본증권: 잔액 4,472억 · 연 배당 313.5억 → 잔액이 0이 아니거나", t)
            self.assertIn("## 판정 기준 (앱 제공 · 바꾸지 말 것)", t); self.assertIn("- 후속 프롬프트는 쓰지 말 것(대조 단계에서 만든다).", t)
            self.assertIn("## 자료 1. 앱이 이미 아는 사실", t); self.assertIn("## 자료 2. 이 회사가 뽑힌 이유", t); self.assertIn("이유 한 줄", t)
            self.assertIn("재분류 가능성 — 원문 확인 필요", t); self.assertIn("1년 내 만기 비중 = 유동 차입금·사채 19,411 ÷ 차입금·사채(리스 제외) 25,364 = **76.5%**", t)
            self.assertNotIn("## 10. 이어서 조사할 질문", t)
        self.assertIn("(공시 업종코드 ", r["parts"][1]["text"])
        cmp_t = r["parts"][3]["text"]
        self.assertIn(f"# 조사 결과 대조 — 가상인더({code}) · 기준일 2026-12-07", cmp_t); self.assertIn("[답변 3]", cmp_t)
        self.assertIn("필요치 631억", cmp_t); self.assertIn("───── 후속 템플릿 시작 ─────", cmp_t)
        self.assertIn(f"요청 번호: P-{code}-2026-12-07-[차수]", r["parts"][4]["text"])
        old = research.build(conn, code, P, "P", "이유 한 줄")
        self.assertIn("## 10. 이어서 조사할 질문", old); self.assertNotIn("기준 자료", old); self.assertNotIn("조사양식 v4.2", old)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM facts").fetchone()[0], n0)
        conn.close()

    def test_hidden_debt_small_identified(self):
        """2026-11-28(예스티): 본문 차입금이 0이거나 이자에 비해 너무 작으면 '미식별' — 작은 값으로 계산하지 않음"""
        from analyzer import standards
        E = 1e8
        self.assertTrue(standards.hidden_debt(0, None, 5 * E, 100 * E)[0])                 # 0인데 이자 큼
        self.assertFalse(standards.hidden_debt(0, None, 0.1 * E, 1000 * E)[0])             # 0이고 이자 소액(리스 등)
        self.assertTrue(standards.hidden_debt(1 * E, 1 * E, 5 * E, 1000 * E)[0])           # 이자율 환산 500%
        self.assertFalse(standards.hidden_debt(100 * E, 100 * E, 5 * E, 1000 * E)[0])      # 5% — 정상

    def test_capital_fetch_distinguishes_empty_and_unreadable(self):
        """2026-11-28: 증자 내역 0건이 '정말 없음'인지 '읽지 못함'인지 구분해 기록(예전엔 둘 다 '없음')"""
        import shutil
        from unittest import mock
        tmp = tempfile.mkdtemp(); path = os.path.join(tmp, "t.db")
        shutil.copy(os.path.join(config.DATA_DIR, "analyzer.db"), path)
        conn = db.connect(path); P = config.periods(2026)
        last = lambda c: conn.execute("SELECT ok, n_items, note FROM fetch_log WHERE source='dart_capital' AND stock_code=? ORDER BY id DESC LIMIT 1", (c,)).fetchone()
        cases = {
            "TCAP01": {"status": "013", "message": "조회된 데이타가 없습니다."},
            "TCAP02": {"status": "000", "list": [{"rcept_no": "1", "odd_date": "2022.03.15", "odd_count": "100"}]},
            "TCAP03": {"status": "000", "list": [{"rcept_no": "1", "isu_dcrs_de": "2022.03.15", "isu_dcrs_stle": "무상증자",
                                                  "isu_dcrs_stock_knd": "보통주", "isu_dcrs_qy": "21,213,373"},
                                                 {"rcept_no": "1", "isu_dcrs_de": "-", "isu_dcrs_stle": "-", "isu_dcrs_stock_knd": "-", "isu_dcrs_qy": "-"}]},
        }
        with mock.patch.object(config, "DATA_DIR", tmp), mock.patch.object(pipeline, "RAW_DIR", os.path.join(tmp, "raw")):
            for c, resp in cases.items():
                with mock.patch.object(dart, "get_json", lambda *a, _r=resp, **k: _r):
                    pipeline.fetch_capital(conn, c, P, corp=lambda: "00000000")
        self.assertEqual((last("TCAP01")["ok"], last("TCAP01")["n_items"]), (1, 0)); self.assertIn("상태 013", last("TCAP01")["note"])
        self.assertEqual(last("TCAP02")["ok"], 0); self.assertIn("하나도 읽지 못함", last("TCAP02")["note"]); self.assertIn("odd_date", last("TCAP02")["note"])
        self.assertEqual((last("TCAP03")["ok"], last("TCAP03")["n_items"]), (1, 1)); self.assertIn("무상증자·분할 1건", last("TCAP03")["note"])
        self.assertTrue(os.path.exists(os.path.join(tmp, "raw", "TCAP03", "capital_2025.json")))   # 응답 보관
        # 끝부분 이름으로도 읽음
        self.assertEqual(len(pipeline.parse_capital({"list": [{"x_de": "20220315", "x_stle": "무상증자", "x_knd": "보통주", "x_qy": "5"}]})), 1)
        conn.close()

    def test_audit_full_check(self):
        """2026-11-28 전수 점검: 읽기만 하고, 계산 빠짐·자료 충돌·저장값 불일치·주식 수 급변을 찾아냄"""
        import shutil
        from unittest import mock
        from analyzer import audit
        tmp = tempfile.mkdtemp(); path = os.path.join(tmp, "t.db")
        shutil.copy(os.path.join(config.DATA_DIR, "analyzer.db"), path)
        conn, code = _make_fake077(path)
        P = config.periods(2026)
        pipeline.compute(conn, code, P)
        db.put_fact(conn, code, 2024, "op_margin", 99.0, unit="%", basis="CFS", source="derived", source_ref="틀린 값")   # 일부러 틀린 저장값
        conn.commit()
        n_facts = conn.execute("SELECT COUNT(*) FROM facts").fetchone()[0]
        with mock.patch.object(config, "DATA_DIR", tmp):
            res = audit.run(conn, P)
            self.assertIsNotNone(audit.latest())
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM facts").fetchone()[0], n_facts)          # 아무것도 고치지 않음
        by = {c["id"]: {x["code"]: x["items"] for x in c["companies"]} for c in res["checks"]}
        self.assertIn(code, by["A4"])                                                                 # 2023 부호 다름
        self.assertTrue(any("영업이익률" in m and "99.00" in m for m in by["B1"].get(code, [])))       # 저장값 ≠ 다시 계산
        self.assertNotIn(code, by["B2"])                                                              # 방금 계산했으니 빠짐 없음
        self.assertIn(code, by["C2"])                                                                 # 기준일 주가 없음/오래됨 또는
        self.assertIn("# 전수 점검 결과", res["text"])
        conn.close()

    def test_restated_first_and_price_history(self):
        """2026-11-28 사용자 결정: 대표값은 나중에 고쳐 실은 숫자(처음 보고한 숫자는 메모) · 시가총액 = 당시 실제 종가 × 그해 주식 수 ·
        주당 값 = 거래소 수정 계수(수정주가 ÷ 당시 종가) · 과거 수정주가가 바뀌면 다시 받을 표시"""
        import shutil
        from unittest import mock
        from analyzer.collectors import kiwoom
        tmp = tempfile.mkdtemp(); path = os.path.join(tmp, "t.db")
        shutil.copy(os.path.join(config.DATA_DIR, "analyzer.db"), path)
        conn = db.connect(path); P = config.periods(2026); code = "TRS001"
        db.ensure_company(conn, code, "가상재작성")
        for ry, rc, col, v in ((2022, "R2022", "당기", 100e8), (2023, "R2023", "전기", 80e8)):
            db.add_observation(conn, code, 2022, "acc_revenue", v, unit="원", basis="CFS", source="DART", source_ref=rc, report_year=ry, col=col)
        pipeline.select_facts(conn, code, 2022, "FY")
        r = db.current_fact(conn, code, 2022, "acc_revenue")
        self.assertEqual(r["value"], 80e8); self.assertIn("처음 보고한 숫자 10,000,000,000", r["status_note"])
        # 10년 주가 기록(키움 가짜): 2020 연말 수정주가 1,000 · 당시 종가 5,000(그 뒤 5:1 분할)
        rows_a = [("20201230", 1000, None), ("20211230", 1200, None), ("20261127", 1500, None)]
        rows_r = [("20201230", 5000, None), ("20211230", 1200, None), ("20261127", 1500, None)]
        fake = lambda c, d, pages=1, adjusted=True: {"source": "Kiwoom", "basis": "b", "ref": "k" + ("" if adjusted else "r"),
                                                     "rows": rows_a if adjusted else rows_r}
        with mock.patch.object(kiwoom, "daily", fake):
            self.assertTrue(pipeline.refresh_price_history(conn, code, P))
        fm = db.fact_map(conn, code)
        self.assertEqual(fm[(2020, "price_close")]["value"], 1000); self.assertEqual(fm[(2020, "price_close_raw")]["value"], 5000)
        fac = pipeline.share_factors(conn, code, fm)
        self.assertAlmostEqual(fac[2020][0], 0.2); self.assertNotIn(2021, fac)
        # 과거 수정주가가 바뀌면 바뀐 해를 돌려줌(→ 10년 기록 다시 받음)
        self.assertEqual(pipeline.ingest_prices(conn, code, {"source": "Kiwoom", "basis": "b", "ref": "k", "rows": [("20201230", 500, None)]}, 2026), [2020])
        conn.close()

    def test_audit_raw_lines_evidence(self):
        from analyzer import audit
        from unittest import mock
        tmp = tempfile.mkdtemp()
        os.makedirs(os.path.join(tmp, "TEV001"))
        with open(os.path.join(tmp, "TEV001", "dart_2024_11011_CFS_R1.json"), "w", encoding="utf-8") as f:
            json.dump({"list": [{"sj_div": "BS", "account_nm": "단기차입부채", "account_id": "x", "thstrm_amount": "1000000000000", "frmtrm_amount": "-"},
                                {"sj_div": "BS", "account_nm": "자산총계", "account_id": "ifrs-full_Assets", "thstrm_amount": "5", "frmtrm_amount": "5"}]}, f)
        with mock.patch.object(pipeline, "RAW_DIR", tmp):
            t = audit.raw_lines("TEV001", "R1", r"차입|사채")
        self.assertIn("단기차입부채", t); self.assertIn("10,000", t); self.assertNotIn("자산총계", t)
        from analyzer.collectors import dart
        self.assertTrue(dart.SUM["acc_debt"].search("단기차입부채"))

    def test_attrib_split_discontinued(self):
        """2026-11-28 전수 점검 원본 줄로 확인한 실제 모양: 중단영업이 있으면 지배 귀속을 계속·중단으로 나눠 싣고 표준 ID를 계속영업분에만 붙임"""
        from analyzer.collectors import dart
        E = 1e8
        R = lambda sj, nm, v, aid="-표준계정코드 미사용-": {"sj_div": sj, "account_nm": nm, "account_id": aid, "thstrm_amount": str(v * E)}
        PL, OW, NC = "ifrs-full_ProfitLoss", "ifrs-full_ProfitLossAttributableToOwnersOfParent", "ifrs-full_ProfitLossAttributableToNoncontrollingInterests"
        cases = {
            "삼성전기 2019": ([R("CIS", "계속영업이익", 6195), R("CIS", "세후중단영업손익", -914), R("CIS", "당기순손익", 5280, PL),
                            R("CIS", "지배기업 소유주지분", 6057, OW), R("CIS", "비지배지분", 138, NC), R("CIS", "지배기업 소유주지분", 5143)], 5143),
            "LG이노텍 2020": ([R("IS", "계속영업 당기순이익", 3309, "ifrs-full_ProfitLossFromContinuingOperations"), R("IS", "당기순이익", 2361, PL),
                             R("IS", "지배기업의 소유주지분", 3309, OW), R("IS", "비지배지분", 0, NC), R("IS", "지배기업의 소유주지분", -948)], 2361),
            "덕산하이메탈 2023": ([R("CIS", "지배지분포괄이익", 51, "ifrs-full_ComprehensiveIncomeAttributableToOwnersOfParent"), R("CIS", "당기순이익(손실)", 33, PL),
                              R("CIS", "지배지분순이익(중단영업)", 153), R("CIS", "비지배지분순이익(손실)", -23, NC), R("CIS", "지배지분순이익(계속영업)", -97, OW)], 56),
            "ISC 2018": ([R("CIS", "중단영업이익(손실)", -4, "ifrs_ProfitLossFromDiscontinuedOperations"), R("CIS", "당기순이익", 122, "ifrs_ProfitLoss"),
                         R("CIS", "계속영업손익", 138, "ifrs_ProfitLossAttributableToOwnersOfParent"), R("CIS", "중단영업손익", -4),
                         R("CIS", "비지배지분 귀속 당기순이익", -12, "ifrs_ProfitLossAttributableToNoncontrollingInterests")], 134),
        }
        for k, (L, exp) in cases.items():
            v = dart._find(L, "acc_ni_owner", "thstrm_amount")
            self.assertIsNotNone(v, k); self.assertAlmostEqual(v / E, exp, delta=0.5, msg=k)

    def test_one_report_per_year(self):
        """2026-11-28 전수 점검: 한 해의 계정은 한 보고서(기준 보고서)에서 — 계정마다 다른 보고서가 섞여 지배 + 비지배 ≠ 당기순이익이 되지 않게"""
        import shutil
        tmp = tempfile.mkdtemp(); path = os.path.join(tmp, "t.db")
        shutil.copy(os.path.join(config.DATA_DIR, "analyzer.db"), path)
        conn = db.connect(path); code = "TOR001"
        db.ensure_company(conn, code, "가상기준보고서")
        add = lambda k, v, ry, rc, col: db.add_observation(conn, code, 2018, k, v, unit="원", basis="CFS", source="DART", source_ref=rc, report_year=ry, col=col)
        add("acc_revenue", 500e8, 2019, "R2019", "전기"); add("acc_ni", 16990e8, 2019, "R2019", "전기"); add("acc_ni_owner", 16511e8, 2019, "R2019", "전기")
        add("acc_ni_owner", 16515e8, 2020, "R2020", "전전기")           # 더 최근 보고서에 지배순이익만 실림
        pipeline.select_facts(conn, code, 2018, "FY")
        self.assertEqual(db.current_fact(conn, code, 2018, "acc_ni_owner")["value"], 16511e8)
        conn.close()

    def test_base_report_and_attrib_rules_v8(self):
        """2026-11-29 전수 점검: 기준 보고서는 핵심 계정이 가장 많이 실린 것 · 지배·비지배는 그 보고서에서만 · 비지배 줄이 있으면 0으로 보지 않음"""
        import shutil
        from analyzer.collectors import dart
        E = 1e8
        R = lambda nm, v, aid="-표준계정코드 미사용-": {"sj_div": "IS", "account_nm": nm, "account_id": aid, "thstrm_amount": str(v * E)}
        L = [R("당기순이익", 5426, "ifrs-full_ProfitLoss"), R("지배기업소유주지분", 5378, "ifrs-full_ProfitLossAttributableToOwnersOfParent"),
             R("비지배지분", 48, "ifrs-full_ProfitLossAttributableToNoncontrollingInterests")]
        self.assertAlmostEqual(dart._find(L, "acc_ni_owner", "thstrm_amount") / E, 5378)
        L2 = [R("당기순이익", 5426, "ifrs-full_ProfitLoss"), R("지배기업소유주지분", 5378, "ifrs-full_ProfitLossAttributableToOwnersOfParent"),
              R("비지배지분", 300, "ifrs-full_ProfitLossAttributableToNoncontrollingInterests")]        # 합이 안 맞음 — 비지배를 0으로 보고 받아들이지 않음
        self.assertIsNone(dart._find(L2, "acc_ni_owner", "thstrm_amount"))
        tmp = tempfile.mkdtemp(); path = os.path.join(tmp, "t.db")
        shutil.copy(os.path.join(config.DATA_DIR, "analyzer.db"), path)
        conn = db.connect(path); code = "TBR001"
        db.ensure_company(conn, code, "가상기준보고서2")
        add = lambda k, v, ry, rc, col: db.add_observation(conn, code, 2017, k, v, unit="원", basis="CFS", source="DART", source_ref=rc, report_year=ry, col=col)
        for k, v in (("acc_revenue", 100), ("acc_ni", 10), ("acc_assets", 300), ("acc_liab", 100), ("acc_eq", 200), ("acc_ni_owner", 9)):
            add(k, v * E, 2018, "R2018", "전기")
        add("acc_assets", 301 * E, 2019, "R2019", "전전기"); add("acc_ni_owner", 7 * E, 2019, "R2019", "전전기")   # 더 최근이지만 일부만
        pipeline.select_facts(conn, code, 2017, "FY")
        f = lambda k: db.current_fact(conn, code, 2017, k)["value"]
        self.assertEqual((f("acc_assets"), f("acc_liab"), f("acc_eq"), f("acc_ni_owner")), (300 * E, 100 * E, 200 * E, 9 * E))
        conn.close()

    def test_derived_cleared_when_input_gone(self):
        """2026-11-30 전수 점검 B1: 입력(지배순이익)이 비워지면 예전 ROE도 지움 — 계산값은 지금 입력을 따라야 함"""
        import shutil
        tmp = tempfile.mkdtemp(); path = os.path.join(tmp, "t.db")
        shutil.copy(os.path.join(config.DATA_DIR, "analyzer.db"), path)
        conn, code = _make_fake077(path); P = config.periods(2026)
        pipeline.compute(conn, code, P)
        self.assertIsNotNone(db.current_fact(conn, code, 2024, "roe")["value"])
        for k in ("acc_ni_owner", "acc_ni"):
            db.put_fact(conn, code, 2024, k, None, unit="원", basis="CFS", source="DART", source_ref="R2024", clear=True)
        conn.commit()
        pipeline.compute(conn, code, P)
        self.assertIsNone(db.current_fact(conn, code, 2024, "roe")["value"])
        conn.close()

    def test_crev_industry_breadth(self):
        """2026-11-30 K탭 전체 회사·업종: 내년 영업이익 3개월 수정률로 상향·하향, WICS 업종 확산 지수, 우호 전환 표시"""
        import shutil
        from analyzer import crev, profile
        tmp = tempfile.mkdtemp(); path = os.path.join(tmp, "t.db")
        shutil.copy(os.path.join(config.DATA_DIR, "analyzer.db"), path)
        conn = db.connect(path); P = config.periods(2026); ty = 2027
        profile.ensure(conn)
        # 반도체 4곳: 8월 → 11월에 3곳 상향(+10%), 1곳 하향 / 8월 이전(5→8월)은 모두 유지
        series = {"TCR001": (100, 100, 110), "TCR002": (200, 200, 220), "TCR003": (50, 50, 60), "TCR004": (80, 80, 70)}
        for code, (v5, v8, v11) in series.items():
            db.ensure_company(conn, code, code)
            conn.execute("INSERT OR REPLACE INTO company_profile(stock_code, wics) VALUES (?, '반도체와반도체장비')", (code,))
            db.add_consensus_history(conn, code, [(ty, "op_income", "2026-05-29", v5, "억원"), (ty, "op_income", "2026-07-31", v5, "억원"), (ty, "op_income", "2026-08-28", v8, "억원"),
                                                  (ty, "op_income", "2026-10-30", v8, "억원"), (ty, "op_income", "2026-11-27", v11, "억원")])
        db.add_consensus(conn, "TCR004", ty, "op_income", 70, "WiseReport", "2026-11-27", unit="억원", n_estimates=1)   # 원천 1 → 업종 집계에서 뺌
        conn.commit()
        r = crev.compute(conn, P)
        self.assertTrue(r["available"]); self.assertEqual(r["target_year"], ty)
        c = {x["code"]: x for x in r["companies"]}
        self.assertEqual(c["TCR001"]["dir"], "상향"); self.assertEqual(c["TCR004"]["dir"], "하향"); self.assertTrue(c["TCR004"]["single"])
        ind = next(i for i in r["industries"] if i["industry"] == "반도체와반도체장비")
        self.assertEqual((ind["n"], ind["up"], ind["down"], ind["single"]), (3, 3, 0, 1))
        self.assertEqual(ind["breadth"], 1.0); self.assertEqual(ind["basis"], "WICS")
        self.assertEqual(ind["signal"], "우호 전환")                       # 한 달 전(10월: 5→8월 대비 유지 → 0)보다 좋아짐
        self.assertEqual(crev.classify(None, "흑자전환"), "상향"); self.assertEqual(crev.classify(-2.0, None), "유지")
        conn.close()

    def test_da_total_and_stale_consensus_flag(self):
        """2026-12-01 대한유화: 상각비 합계 줄만 있어도 EBITDA 계산 · 올해 컨센서스 < 이미 발표된 누적 실적이면 '갱신 늦음 의심'"""
        import shutil
        from analyzer import standards, research, goodco
        E = 1e8
        g = {(2025, "acc_da_total"): 500 * E}
        self.assertEqual(standards.da_amount(lambda y, k: g.get((y, k)), 2025)[0], 500 * E)
        self.assertEqual(standards.da_amount(lambda y, k: None, 2025, wr_ebitda=700 * E, op=200 * E)[0], 500 * E)   # WiseReport EBITDA − 영업이익
        tmp = tempfile.mkdtemp(); path = os.path.join(tmp, "t.db")
        shutil.copy(os.path.join(config.DATA_DIR, "analyzer.db"), path)
        conn, code = _make_fake077(path); P = config.periods(2026)
        db.put_fact(conn, code, 2025, "acc_da_total", 150 * E, unit="원", basis="CFS", source="DART", source_ref="R2025")
        db.put_fact(conn, code, 2025, "acc_dep", None, unit="원", basis="CFS", source="DART", source_ref="R2025", clear=True)
        db.put_fact(conn, code, 2026, "acc_op", 400 * E, period="Q3", unit="원", basis="CFS", source="DART", source_ref="Q3b")   # 누적 400억 > 컨센 339억
        conn.commit()
        pipeline.compute(conn, code, P)
        t = goodco.nd_ebitda_text(goodco.Data(conn, code, P), 2025)
        self.assertIn("EBITDA 187억", t); self.assertIn("합계 줄", t)                          # 37 + 150
        fl = research.consensus_flags(conn, code, P)
        self.assertTrue(any(x.startswith("컨센서스 갱신 늦음 의심") and "339" in x and "400" in x for x in fl))
        self.assertIn("갱신되지 않았을 가능성", research.build(conn, code, P, "P", "t"))
        conn.close()

    def test_crev_phase_labels(self):
        """2026-12-01 사용자 결정: 한 달 단위 7단계 + 이어진 달 수·누계 + 바로 뒤집힘"""
        from analyzer import crev
        M = ["2026-06", "2026-07", "2026-08", "2026-09", "2026-10", "2026-11"]
        mk = lambda vals: {m: (m + "-28", v) for m, v in zip(M, vals)}
        ph = lambda vals: crev.phase(mk(vals), M)
        self.assertEqual(ph([100, 90, 80, 70, 70.2, 70.1])["phase"], "횡보")
        r = ph([100, 100, 90, 80, 70, 70.3])
        self.assertEqual((r["phase"], r["months"]), ("하향 멈춤", 3)); self.assertAlmostEqual(r["cum"], -30.0, delta=0.1)
        r = ph([100, 100, 100, 90, 80, 70])
        self.assertEqual((r["phase"], r["months"]), ("하향 중", 3))
        self.assertEqual(ph([100, 100, 100, 100, 100, 95])["phase"], "하향 시작")
        r = ph([100, 100, 90, 80, 70, 77])
        self.assertEqual(r["phase"], "상향 시작"); self.assertEqual(r["after"]["phase"], "하향"); self.assertEqual(r["after"]["months"], 3)
        self.assertEqual(ph([100, 100, 100, 110, 121, 121])["phase"], "상향 멈춤")
        self.assertEqual(ph([100, 100, 100, 100, 110, 121])["phase"], "상향 중")
        self.assertIsNone(crev.phase({}, M))

    def test_crev_phase_summary(self):
        """2026-12-01 '가': 단계 → 나빠지는 쪽·좋아지는 쪽 요약(60%) + 바닥·꺾임 신호(2곳)"""
        from analyzer import crev
        s1 = crev.summarize({"상향 시작": 3, "상향 중": 13, "상향 멈춤": 1, "횡보": 2, "하향 시작": 6, "하향 중": 6, "하향 멈춤": 2})
        self.assertEqual((s1["bad"], s1["flat"], s1["good"]), (13, 2, 18)); self.assertTrue(s1["label"].startswith("엇갈림(좋아지는"))
        self.assertIn("바닥 신호", s1["signals"])
        self.assertEqual(crev.summarize({"상향 시작": 1, "상향 중": 2, "상향 멈춤": 1})["label"], "좋아지는 쪽 우세")
        self.assertEqual(crev.summarize({"횡보": 1, "하향 시작": 2, "하향 중": 1, "하향 멈춤": 1})["label"], "나빠지는 쪽 우세")
        self.assertEqual(crev.summarize({"횡보": 1})["label"], "변화 적음(횡보 우세)")
        self.assertIsNone(crev.summarize({}))

    def test_screener_full3_new_and_gone(self):
        """2026-12-02: 올해~내후년 3개 연도 추정 기준으로 '새로 생김'(직전 미달 → 충족, DB에 없음)·'사라짐'(DB에 있는데 빠짐) · 매달 자동 확인"""
        import shutil
        from unittest import mock
        from analyzer import screener, server
        cy = config.periods(None)["current"]
        it = {"has": True, "years": [cy, cy + 1, cy + 2]}
        screener._mark_full3(it, {"has": True, "years": [cy, cy + 1], "full3": False})
        self.assertTrue(it["full3"]); self.assertEqual(it["became_full"], __import__("datetime").date.today().isoformat())
        first = {"has": True, "years": [cy, cy + 1, cy + 2]}
        screener._mark_full3(first, {})                                       # 처음 확인 = 기준선(새로 생김 아님)
        self.assertTrue(first["full3"]); self.assertIsNone(first["became_full"])
        tmp = tempfile.mkdtemp()
        conn = db.connect(os.path.join(tmp, "x.db")) if False else db.connect()
        dbcode = conn.execute("SELECT stock_code FROM companies LIMIT 1").fetchone()[0]
        data = {"checked": {"T00001": dict(it, name="새회사"), "T00002": dict(first, name="기준선회사"),
                            dbcode: {"has": True, "years": [cy], "full3": False, "name": "DB회사"}}}
        with mock.patch.object(config, "DATA_DIR", tmp):
            screener.save(data)
            r = screener.results(conn)
            self.assertEqual([x["code"] for x in r["new_full"]], ["T00001"])
            self.assertEqual({x["code"] for x in r["full_not_db"]}, {"T00001", "T00002"})
            self.assertEqual([x["code"] for x in r["gone"]], [dbcode])
            self.assertTrue(screener.auto_due())                              # 전체 확인 기록 없음
            data["full_finished_at"] = __import__("datetime").datetime.now().isoformat(" ", "seconds")
            screener.save(data)
            self.assertFalse(screener.auto_due())
            import datetime as _d
            self.assertEqual(screener.next_auto_date("2026-12-02 03:00:00"), _d.date(2027, 1, 1))     # 다음 달 1일
            self.assertEqual(screener.next_auto_date("2026-05-31 23:00:00"), _d.date(2026, 6, 1))
            self.assertTrue(screener.auto_due(_d.date(2099, 1, 1)))
            with mock.patch.object(screener, "auto_due", lambda: True), mock.patch.object(screener, "start", lambda **k: True):
                server.COLLECTOR["state"] = "수집 중"
                self.assertFalse(server.auto_scan_round())                    # 자동 수집 중이면 기다림
                server.COLLECTOR["state"] = "대기"
                self.assertTrue(server.auto_scan_round())
        conn.close()

    def test_recalc_once_after_install(self):
        """2026-11-28: 새 해석·계산 규칙은 설치 뒤 '새 버전 준비'에서 회사마다 한 번 적용(예전엔 그 회사가 다시 수집될 때까지 옛 값이 남았음)"""
        import shutil
        tmp = tempfile.mkdtemp(); path = os.path.join(tmp, "t.db")
        shutil.copy(os.path.join(config.DATA_DIR, "analyzer.db"), path)
        conn, code = _make_fake077(path)
        P = config.periods(2026)
        db.put_fact(conn, code, 2023, "eps", 125, unit="원", basis="CFS", source="derived", source_ref="옛 계산")     # 옛 버전이 계산해 둔 값
        self.assertIn(code, pipeline.recalc_todo(conn))
        self.assertEqual(db.current_fact(conn, code, 2023, "eps")["value"], 125)          # 아직 옛 값
        pipeline.recalc_one(conn, code, P, has_key=False)
        self.assertIsNone(db.current_fact(conn, code, 2023, "eps")["value"])              # 자료 충돌 반영
        self.assertNotIn(code, pipeline.recalc_todo(conn))                              # 한 번만
        conn.close()

    def test_fairper_formula_guards_and_payload(self):
        from analyzer import fairper
        # 1) 공식 값
        per, why = fairper.fair_per(0.12, 0.10, 0.03)
        self.assertAlmostEqual(per, 10.714, places=3)
        self.assertIsNone(why)
        self.assertAlmostEqual(per * 1000 * 0.83, 8892.9, places=1)
        # 2) 막는 조건
        self.assertIn("ROE ≤ g", fairper.fair_per(0.03, 0.10, 0.03)[1])
        self.assertIn("Ke − g", fairper.fair_per(0.10, 0.04, 0.03)[1])
        # 3) ROE = Ke면 성장과 무관하게 1/Ke
        for g in (0.0, 0.02, 0.04):
            self.assertAlmostEqual(fairper.fair_per(0.10, 0.10, g)[0], 10.0, places=9)
        # 4) 항등식: ROE = EPS/BPS 이면 PER × EPS = (ROE − g)/(Ke − g) × BPS
        for roe, ke, g, bps in ((0.15, 0.09, 0.03, 20000.0), (0.08, 0.11, 0.02, 5000.0)):
            eps = roe * bps
            self.assertAlmostEqual(fairper.fair_per(roe, ke, g)[0] * eps, (roe - g) / (ke - g) * bps, delta=1e-9)
        # 5) 시드 213500: 세 해 행, 예외 없음, 원천 1곳인 해에 '원천 대기'
        conn = db.connect()
        P = config.periods(2026)
        pl = fairper.payload(conn, "213500", P)
        cur = next(r for r in pl["rows"] if r["code"] == "213500")
        self.assertIn("data", cur)
        res = fairper.compute(cur["data"])
        self.assertEqual([r["y"] for r in res["rows"]], [2026, 2027, 2028])
        d = dict(cur["data"], years=[dict(y, n_est=1 if i == 1 else y["n_est"]) for i, y in enumerate(cur["data"]["years"])])
        rows = fairper.compute(d)["rows"]
        self.assertIn("판정 못 함(원천 대기)", rows[1]["tags"])
        self.assertTrue(all(r["n_est"] is None or r["n_est"] > 1 or "판정 못 함(원천 대기)" in r["tags"] for r in res["rows"]))
        # ROE 이월: 기말 자본 = 기초 + 보정 순이익 × (1 − d)
        r0 = res["rows"][0]
        self.assertAlmostEqual(r0["e_end"], r0["e_start"] + r0["ni"] * (1 - cur["data"]["d"]), places=6)
        self.assertEqual(len(fairper.sensitivity(cur["data"])), 3)
        conn.close()

    def test_delete_companies_backup_and_doca_cleanup(self):
        import sqlite3
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "t.db")
            raw = sqlite3.connect(path)                     # 되돌린 기능이 만들었던 표가 남아 있는 DB
            raw.execute("CREATE TABLE node_judgments (id INTEGER, stock_code TEXT)")
            raw.execute("CREATE TABLE peer_groups (id INTEGER, target TEXT)")
            raw.commit(); raw.close()
            conn = db.connect(path)
            have = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertFalse(have & set(db.DOCA_TABLES))        # 4) 표 삭제
            self.assertIn("facts", have)
            db.ensure_company(conn, "213500", "한솔제지")
            conn.execute("UPDATE companies SET created_at='2026-11-01 09:00:00' WHERE stock_code='213500'")
            for c, t in (("000001", "2026-11-15 10:00:05"), ("000002", "2026-11-15 10:00:09"), ("000003", "2026-11-15 12:00:00")):
                db.ensure_company(conn, c, "가짜" + c)
                conn.execute("UPDATE companies SET created_at=? WHERE stock_code=?", (t, c))
            conn.execute("INSERT INTO fetch_log(source, key, fetched_at, ok, n_items) VALUES ('doca_import', 'x', '2026-11-15 10:00:10', 1, 3)")
            conn.execute("INSERT INTO facts(stock_code, fiscal_year, period, metric, value, is_current, status, version) VALUES ('000001', 2025, 'FY', 'revenue', 1, 1, 'VERIFIED', 1)")
            conn.execute("INSERT INTO news(stock_code, published, title) VALUES ('000001', '2026-11-15', 't')")
            conn.commit()
            self.assertEqual(db.doca_added(conn), ["000001", "000002"])   # 가져오기 시각 직전 10분 안에 등록된 기업만
            bk = db.backup(path)
            self.assertTrue(os.path.exists(bk))
            res = db.delete_companies(conn, ["000001", "000002"])
            self.assertEqual(res.get("companies"), 2)
            self.assertEqual((res.get("facts"), res.get("news")), (1, 1))
            left = [r[0] for r in conn.execute("SELECT stock_code FROM companies ORDER BY 1")]
            self.assertEqual(left, ["000003", "213500"])
            self.assertEqual(sqlite3.connect(bk).execute("SELECT COUNT(*) FROM companies").fetchone()[0], 4)   # 백업에는 지우기 전 그대로
            conn.close()

    def test_nodeview_knowledge_engine(self):
        from unittest import mock
        from analyzer import nodeview
        K = nodeview.knowledge()
        self.assertGreaterEqual(len(K["nodes"]), 50)
        for n in K["nodes"].values():                          # 사전 무결성: 없는 흐름·범위 밖 영향 없음
            for t, v in n["themes"].items():
                self.assertIn(t, K["themes"], n["id"])
                self.assertTrue(-2 <= v <= 2)
        # 연결: 사용자 > Claude 검토 > 이름 낱말(긴 것 우선) > 업종코드
        self.assertEqual(nodeview.link_segment("인쇄용지, 특수지", "171", K, {}, {})[0], "paper_print")
        self.assertEqual(nodeview.link_segment("제품(수출)", "211", K, {}, {})[0], "pharma")
        self.assertEqual(nodeview.link_segment("제품(수출)", "211", K, {}, {"제품(수출)": "botulinum"}), ("botulinum", "Claude 검토"))
        self.assertEqual(nodeview.link_segment("제품(수출)", "211", K, {"제품(수출)": "cdmo"}, {"제품(수출)": "botulinum"})[1], "사용자 지정")
        self.assertTrue(nodeview.is_generic("용역부문 등") and nodeview.is_generic("제품(내수)") and not nodeview.is_generic("산업용지"))
        # 판정 규칙: 같은 입력이면 같은 답, 문턱대로
        node = {"themes": {"T_DIGITAL": -2}}
        cs = {"op_rev3": (-10.0, 2027), "fwd_g": 0.0, "rev_g2": -0.06}
        a = nodeview.judge(node, K, {"pct": 70}, cs, (-1, "x"))
        self.assertEqual(a, nodeview.judge(node, K, {"pct": 70}, cs, (-1, "x")))
        self.assertEqual(a["verdict"], "비우호")
        self.assertAlmostEqual(a["score"], -2 * K["themes"]["T_DIGITAL"]["strength"] - 1 - 1, places=6)
        self.assertEqual(a["confidence"], "높음")
        b = nodeview.judge({"themes": {}}, K, {"pct": 20}, {"op_rev3": None, "fwd_g": None}, (None, "없음"))
        self.assertEqual((b["verdict"], b["confidence"]), ("중립", "낮음"))
        half = nodeview.judge({"themes": {}}, K, {"pct": 20}, {"op_rev3": (5.0, 2027), "fwd_g": 0.1}, (None, ""))
        self.assertEqual((half["score"], half["verdict"]), (1.0, "약한 우호"))     # 비중 60% 미만이면 회사 숫자 절반
        s1, _ = nodeview.structural({"themes": {"T_AI": 2, "T_GRID": 2}}, K)
        self.assertEqual(s1, 2.0)                                                     # −2~+2로 자름
        # Claude 검토 넣기: 형식 검사·합치기
        clean, notes = nodeview.validate_review({"themes": [{"id": "T_AI", "strength": 5}], "nodes": [{"id": "botulinum", "themes": {"T_AGING": 3, "T_KCULT": 1}}],
                                                 "links": [{"stock_code": "086900", "segment": "제품(수출)", "node": "botulinum"}, {"stock_code": "x", "segment": "a", "node": "b"}],
                                                 "verdicts": [{"stock_code": "086900", "segment": "제품(수출)", "verdict": "우호"}, {"stock_code": "086900", "segment": "a", "verdict": "좋음"}]}, K)
        self.assertEqual(clean["themes"][0]["strength"], 1.0)
        self.assertEqual(clean["nodes"][0]["themes"], {"T_KCULT": 1})
        self.assertEqual((len(clean["links"]), len(clean["verdicts"]), len(notes)), (1, 1, 3))
        with tempfile.TemporaryDirectory() as d, mock.patch.object(config, "DATA_DIR", d):
            nodeview.save_review(clean)
            nodeview.save_review({"as_of": "2026-12-01", "themes": [], "nodes": [], "links": [{"stock_code": "086900", "segment": "제품(수출)", "node": "cdmo"}], "verdicts": []})
            K2 = nodeview.knowledge()
            self.assertEqual(K2["review"]["links"], [{"stock_code": "086900", "segment": "제품(수출)", "node": "cdmo"}])   # 같은 사업부는 새 것으로
            self.assertEqual(len(K2["review"]["verdicts"]), 1)                                                                # 이전 판정은 유지
            self.assertEqual(K2["themes"]["T_AI"]["strength"], 1.0)
            self.assertTrue(os.listdir(os.path.join(d, "backup")))                                                            # 이전 검토 파일 보관
        # 실제 DB 회사로 끝까지(예외 없음, 기록)
        conn = db.connect()
        r = nodeview.company(conn, "213500", config.periods(2026))
        self.assertTrue(any(x.get("node_id") == "paper_print" and x["verdict"] in ("비우호", "약한 비우호") for x in r["segments"]))
        self.assertTrue(any(x.get("excluded") for x in r["segments"]))     # 용역부문 등(1.3%) 판정 제외
        conn.close()

    def test_profile_definition_and_roles(self):
        from analyzer import profile, nodeview
        page = ('<li class="dot_cmp" data-cd="1">동사는 2016년 A사의 드라마 사업본부가 물적분할되어 설립된 방송영상물 제작 전문기업으로, 2017년 상장함.</li>'
                '<li class="dot_cmp" data-cd="1">드라마 콘텐츠를 기획·제작하여 방송국, 미디어 플랫폼, 해외시장에 공급하고 있음.</li> WICS : 방송과엔터테인먼트 &nbsp;')
        w = profile.parse_wr(page)
        self.assertEqual((len(w["lines"]), w["wics"]), (2, "방송과엔터테인먼트"))
        K = nodeview.knowledge()
        prof = {"wr_lines": w["lines"]}
        self.assertEqual(nodeview.definition(prof), "방송영상물 제작 전문기업")
        found = {nid: biz for nid, sc, kw, biz in nodeview.profile_nodes(prof, K)}
        self.assertNotIn("broadcasting", found)                 # '방송영상물' 안의 '방송'은 세지 않음
        self.assertFalse(found.get("platform", False))           # '플랫폼에 공급'은 고객이지 사업이 아님
        self.assertTrue(found.get("drama"))
        self.assertEqual(nodeview.definition({"wr_lines": ["동사는 1965년 A로 설립되었고, 2015년 B에서 인적분할하여 신설된 국내 최대 지류 제조회사임."]}),
                         "국내 최대 지류 제조회사")
        xml = ('<SECTION-1><TITLE>II. 사업의 내용</TITLE><SECTION-2><TITLE>1. 사업의 개요</TITLE><P>당사는 보툴리눔 톡신을 주력으로 합니다.</P></SECTION-2>'
               '<SECTION-2><TITLE>2. 주요 제품 및 서비스</TITLE><TABLE><TR><TH>사업부문</TH><TH>품목</TH><TH>구체적용도</TH><TH>매출액</TH><TH>비율</TH></TR>'
               '<TR><TD ROWSPAN="2">바이오</TD><TD>메디톡신</TD><TD>보툴리눔 톡신 제제</TD><TE>120</TE><TE>60.0</TE></TR>'
               '<TR><TD>뉴라미스</TD><TD>필러</TD><TE>40</TE><TE>20.0</TE></TR><TR><TD>기타</TD><TD>기타</TD><TD>용역</TD><TE>40</TE><TE>20.0</TE></TR>'
               '<TR><TD>합계</TD><TD></TD><TD></TD><TE>200</TE><TE>100.0</TE></TR></TABLE></SECTION-2></SECTION-1><SECTION-1><TITLE>III. 재무</TITLE></SECTION-1>')
        b = profile.parse_business(xml)
        self.assertIn("보툴리눔", b["overview"])
        self.assertEqual([(x["name"], x["desc"], x["pct"]) for x in b["products"]],
                         [("메디톡신", "보툴리눔 톡신 제제", 60.0), ("뉴라미스", "필러", 20.0), ("기타", "용역", 20.0)])
        self.assertEqual(profile.parse_business("<SECTION-1><TITLE>I. 회사</TITLE></SECTION-1>")["products"], [])
        # 막연한 사업부 이름은 기업개요의 주력 낱말로 연결(업종코드보다 먼저)
        self.assertEqual(nodeview.link_segment("제품(수출)", "211", K, {}, {}, ("botulinum", 3, "보툴리눔"))[0], "botulinum")

    def test_nodeview_freshness_levels(self):
        import datetime as _d
        from analyzer import nodeview
        t = _d.date(2026, 11, 18)
        self.assertEqual(nodeview._age("2026-11-04", t), 14)
        self.assertEqual(nodeview._age("2026-06", t), (t - _d.date(2026, 6, 30)).days)     # 'YYYY-MM' = 그달 말일
        conn = db.connect()
        P = config.periods(2026)
        K = nodeview.knowledge()
        res = nodeview.company(conn, "213500", P, K)
        lv = lambda today: {f["key"]: f["level"] for f in nodeview.freshness(conn, "213500", P, res, K, today)}
        now = lv(_d.date(2026, 11, 18))
        self.assertEqual(now["consensus"], "ok")
        self.assertEqual(lv(_d.date(2026, 11, 25))["consensus"], "warn")           # 21일: 2주 넘음
        self.assertEqual(lv(_d.date(2026, 12, 20))["consensus"], "old")            # 46일: 한 달 넘음
        self.assertEqual(now["annual"], "ok")                                      # 2025년 실적 있음
        P2 = config.periods(2027)
        self.assertEqual({f["key"]: f["level"] for f in nodeview.freshness(conn, "213500", P2, res, K, _d.date(2027, 4, 2))}["annual"], "warn")
        conn.close()

    def test_nodeview_catalog(self):
        from analyzer import nodeview
        with tempfile.TemporaryDirectory() as d:
            conn = db.connect(os.path.join(d, "t.db"))
            db.ensure_company(conn, "213500", "한솔제지")
            nodeview.ensure(conn)
            for day, v in (("2026-11-17", "중립"), ("2026-11-18", "비우호")):      # 회사별 마지막 날 기록만
                conn.execute("INSERT INTO node_verdict_log(day, stock_code, segment, node_id, verdict, score) VALUES (?,?,?,?,?,?)",
                             (day, "213500", "인쇄용지, 특수지", "paper_print", v, -3.0))
            conn.commit()
            cat = nodeview.catalog(conn)
            n = next(x for x in cat["nodes"] if x["id"] == "paper_print")
            self.assertEqual([(x["name"], x["verdict"]) for x in n["links"]], [("한솔제지", "비우호")])
            self.assertEqual(n["score"], -2.0)
            self.assertEqual(n["themes"][0]["id"], "T_DIGITAL")
            t = next(x for x in cat["themes"] if x["id"] == "T_DIGITAL")
            self.assertGreaterEqual(t["n_neg"], 1)
            self.assertEqual((cat["log_day"], cat["n_companies"]), ("2026-11-18", 1))
            conn.close()

    def test_kiwoom_cli_readonly(self):
        import sys
        from unittest import mock
        from analyzer import kiwoom_store
        from analyzer.collectors import kiwoom
        self.assertEqual((kiwoom.num("+9810"), kiwoom.num("-6220", True), kiwoom.num("1,480"), kiwoom.num("")), (9810.0, 6220.0, 1480.0, None))
        for bad in (["domestic", "orders", "buy"], ["domestic", "accounts", "balance"], ["domestic", "stocks", "info", "--confirm"]):
            with self.assertRaises(kiwoom.KiwoomUnavailable):              # 조회 외 명령은 막음
                kiwoom._call(bad)
        with tempfile.TemporaryDirectory() as d:
            fake = os.path.join(d, "kiwoomcli")
            with open(fake, "w", encoding="utf-8") as f:
                f.write("#!" + sys.executable + "\nimport sys, json\na = sys.argv[1:]\n"
                        "if a[:3] == ['domestic','stocks','info']: print(json.dumps({'상장주식':'23801','현재가':'-6220','외인소진률':'+5.73','시가총액':'1480','return_code':0}))\n"
                        "elif a[:3] == ['domestic','candles','daily']: print(json.dumps({'stk_dt_pole_chart_qry':[{'dt':'20261119','cur_prc':'6220'},{'dt':'20251230','cur_prc':'8310'}],'return_code':0}))\n"
                        "elif a[:3] == ['domestic','candles','by-stock']: print(json.dumps({'종목별투자자기관별차트':[{'일자':'20261119','외국인투자자':'-120','기관계':'+50','개인투자자':'+70'}],'return_code':0}))\n"
                        "else:\n    print('단말기 인증에 실패했습니다 (8050): IP가 등록되지 않았습니다', file=sys.stderr); sys.exit(1)\n")
            os.chmod(fake, 0o755)
            with mock.patch.dict(os.environ, {"KIWOOM_CLI": fake}):
                info = kiwoom.stock_info("213500")
                self.assertEqual((info["shares_listed"], info["price"], info["foreign_ratio"]), (23801000.0, 6220.0, 5.73))
                self.assertEqual(kiwoom.daily("213500", "20261119")["rows"][1], ("20251230", 8310.0, None))
                self.assertEqual(kiwoom.flows("213500", "20261119")[0]["foreign"], -120.0)
                with self.assertRaises(kiwoom.KiwoomUnavailable) as cm:
                    kiwoom._call(["doctor"])
                self.assertIn("API 사용신청", str(cm.exception))                # 8050이면 IP 등록 안내
                conn = db.connect(os.path.join(d, "t.db"))
                kiwoom_store.collect(conn, "213500")
                sm = kiwoom_store.summary(conn, "213500")
                self.assertEqual(sm["flows"]["d20"]["foreign_net"], -1.2)       # 백만 원 → 억 원
                self.assertEqual(sm["flows"]["label"], "외국인 순매도 · 기관 순매수")
                conn.close()

    def test_hanjang_node4y(self):
        import io, zipfile
        from unittest import mock
        from analyzer import hanjang, hj_learn
        self.assertEqual(hanjang.map_judgment("<span class='tag t-good'>순풍(약)</span>")[0], "우호")
        self.assertEqual(hanjang.map_judgment("<span class='tag t-mid'>씨앗</span>")[0], "씨앗")
        self.assertEqual(hanjang.map_judgment("<span class='tag t-warn'>걸림(확인형)</span>")[0], "걸림")
        self.assertEqual(hanjang.map_judgment("<span class='tag t-bad'>무엇</span>")[0], "역풍")
        self.assertEqual(hanjang.rep_judgment({"2026": {"judgment": "우호"}, "2027": {"judgment": "중립"}, "2028": {"judgment": "중립"}, "2029": {"judgment": "우호"}}), "우호")  # 같으면 가까운 해
        self.assertEqual(hanjang.guess_kind("④ 사람·지배구조"), "사람")
        self.assertEqual(hanjang.guess_kind("④ 원가·환율"), "원료")
        seed = {"name": "가짜", "asof": "2026-10-30", "nodes_verdict": "<b>방향은 맞음</b>",
                "nodes": [["① 메모리 특수가스", "<span class='tag t-good'>우호</span>", "수요 증가", "몫", "2026 1Q 매출 882억", "감산"],
                          ["② 신사업", "<span class='tag t-mid'>씨앗</span>", "a", "b", "c", "d"],
                          ["③ 사람·지배구조", "<span class='tag t-warn'>걸림</span>", "—", "횡령", "미확정", "확정 공시"]]}
        with tempfile.TemporaryDirectory() as d, mock.patch.object(config, "DATA_DIR", d):
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as z:
                z.writestr("한장조사/123456.json", json.dumps(seed, ensure_ascii=False))
                z.writestr("한장조사/_조사지침.md", "지침")
                z.writestr("../evil.json", "{}")
            conn = db.connect(os.path.join(d, "t.db"))
            rep = hanjang.import_zip(conn, buf.getvalue())
            self.assertEqual(rep["companies"], 1)
            c = hanjang.load(conn, "123456", "claude")
            self.assertEqual([n["rep"] for n in c["nodes"]], ["우호", "씨앗", "걸림"])
            self.assertEqual(c["verdict"], "방향은 맞음")
            # Claude 결과 넣기: 판정 말 정리·원천 1·2029 단계 상한·가격 낱말 경고
            docs, notes = hanjang.validate_claude({"code": "123456", "asof": "2026-11-19", "nodes": [
                {"name": "가스", "kind": "사업부", "demand": "x", "share": "y", "numbers": "z", "triggers": "w",
                 "years": {"2026": {"judgment": "우호", "stage": "숫자", "basis": "실적"}, "2027": {"judgment": "순풍", "stage": "확정", "basis": "목표가 상향"},
                           "2028": {"judgment": "중립", "stage": "확정", "basis": "b"}, "2029": {"judgment": "중립", "stage": "숫자", "basis": "c"}},
                 "evidence": [{"year": 2026, "date": "2026-08-07", "type": "공시", "stage": "숫자", "dir": "+", "title": "잠정실적"}]}], "verdict": "v"})
            self.assertEqual(docs[0]["nodes"][0]["years"]["2027"]["judgment"], "우호")
            warns = hanjang.save(conn, docs[0], "claude", "시험")
            self.assertTrue(any(w.startswith("1.") for w in warns))           # 노드 1개(3~6 권장)
            self.assertTrue(any(w.startswith("6.") for w in warns))           # 우호인데 원천 1
            self.assertTrue(any(w.startswith("7.") for w in warns))           # 2029 단계 상한
            self.assertTrue(any(w.startswith("9.") for w in warns))           # 근거에 목표가
            self.assertEqual(hanjang.load(conn, "123456", "claude")["company"]["version"], 2)
            # 학습 모델: 낱말로 판정을 익힘
            rows = [("우호", "증설 수요 증가 확대", "A"), ("우호", "수요 증가 램프업", "B"), ("우호", "확대 증가 수주", "C"),
                    ("역풍", "수요 감소 감산 부진", "A"), ("역풍", "가격 하락 감소", "B"), ("역풍", "부진 적자 감소", "C"),
                    ("걸림", "횡령 배임 소송", "A"), ("걸림", "전환사채 희석 증자", "B"), ("걸림", "소송 분쟁 최대주주", "C")]
            m = hj_learn.train_rows(rows)
            for t, want in (("증설로 수요 증가", "우호"), ("감산과 부진", "역풍"), ("횡령 혐의 소송", "걸림")):
                p, _ = hj_learn.predict(m, t)
                self.assertEqual(max(p, key=p.get), want, t)
            conn.close()

    def test_hanjang_folder_and_fresh(self):
        import datetime as dtm
        from unittest import mock
        from analyzer import hanjang, hj_learn
        old = {"name": "옛", "asof": "2026-10-30", "nodes": [["① 가스", "<span class='tag t-good'>우호</span>", "a", "b", "c", "d"]]}
        new = {"asof": "2026-11-18", "nodes": [{"name": "칩", "kind": "사업부", "years": {"2026": {"judgment": "우호", "stage": "숫자", "basis": "x"},
                                                                                       "2027": {"judgment": "역풍", "stage": "확정", "basis": "y"}}}]}
        with tempfile.TemporaryDirectory() as d, mock.patch.object(config, "DATA_DIR", d), mock.patch.object(hj_learn, "train", return_value={}):
            f = os.path.join(d, "작업", "한장조사")
            os.makedirs(f)
            for name, obj in (("111111.json", old), ("222222_노드4년.json", new), ("설정.json", {"a": 1})):
                with open(os.path.join(f, name), "w", encoding="utf-8") as fh:
                    json.dump(obj, fh, ensure_ascii=False)
            with open(os.path.join(f, "333333.json"), "w", encoding="utf-8") as fh:
                fh.write("{깨진")
            conn = db.connect(os.path.join(d, "t.db"))
            self.assertIn("error", hanjang.sync_folder(conn))                    # 폴더 미지정
            with self.assertRaises(ValueError):
                hanjang.folder_set(os.path.join(d, "없는폴더"))
            hanjang.folder_set(os.path.join(d, "작업"))                         # 상위 폴더를 골라도 아래까지 찾음
            rep = hanjang.sync_folder(conn)
            self.assertEqual(rep["files"], 4)
            self.assertEqual(sorted(rep["codes"]), ["111111", "222222"])
            self.assertEqual(len(rep["errors"]), 1)
            y = hanjang.load(conn, "222222", "claude")["nodes"][0]["years"]
            self.assertEqual((y["2026"]["judgment"], y["2027"]["judgment"]), ("우호", "역풍"))
            self.assertEqual(hanjang.sync_folder(conn)["changed"], 0)            # 안 바뀐 파일은 다시 안 읽음
            st = hanjang.folder_status(conn)
            self.assertEqual((st["counts"]["ok"], st["counts"]["err"], st["counts"]["skip"]), (2, 1, 1))
            # 신선도: 평소 30일·실적 시즌 14일 노랑, 90일·보고서 기한 지나면 빨강
            F = lambda asof, today: hanjang.claude_fresh(conn, "999999", asof, "", dtm.date.fromisoformat(today))
            self.assertEqual(F("2026-12-01", "2026-12-20")["state"], "ok")
            self.assertEqual(F("2026-11-20", "2026-12-25")["state"], "warn")
            self.assertEqual(F("2027-01-20", "2027-02-10")["state"], "warn")      # 시즌: 21일 > 14일
            self.assertEqual(F("2026-10-30", "2026-11-19")["state"], "old")       # 3분기 보고서 기한(11/14) 넘김
            self.assertEqual(F("2026-06-01", "2026-06-20")["state"], "ok")
            conn.execute("INSERT INTO disclosures(rcept_no, stock_code, rcept_dt, report_nm, reprt_code) VALUES ('1','999999','20260601','반기보고서','11012')")
            self.assertEqual(F("2026-10-30", "2026-11-19")["state"], "ok")       # 공시 자료가 있으면 달력 대신 실제 공시로
            conn.execute("INSERT INTO events(rcept_no, stock_code, rcept_dt, title) VALUES ('2','999999','20261110','영업(잠정)실적(공정공시)')")
            self.assertEqual(F("2026-10-30", "2026-11-19")["state"], "old")
            ov = hanjang.fresh_overview(conn, dtm.date(2026, 11, 19))
            self.assertEqual(sum(ov["counts"].values()), 2)
            # 요청 파일: 70곳씩 · 중복·잘못된 코드 제외 · 형식 지시 없음 · 한장조사 폴더/_앱요청에 새 파일만(기존 파일 그대로)
            before = {n: open(os.path.join(f, n), "rb").read() for n in os.listdir(f)}
            P = config.periods(2026)
            txt, used = hanjang.request_md(conn, ["111111", "111111", "BAD"] + [f"{i:06d}" for i in range(200000, 200100)], P, "refresh")
            self.assertEqual(len(used), 101)
            self.assertEqual(used[0], "111111")
            self.assertIn("기존 조사 지침과 기존 한장조사 파일 모양 그대로", txt)
            self.assertIn("_앱요청` 폴더 안에는 저장하지 마세요", txt)
            self.assertNotIn("years", txt)
            codes = [f"{i:06d}" for i in range(300000, 300150)]
            rep = hanjang.save_requests(conn, codes, P, "new")
            self.assertEqual(rep["dir"], os.path.join(f, "_앱요청"))               # 한장조사 파일이 있는 폴더 안
            self.assertEqual([n for _, n in rep["files"]], [150])                 # 한 파일 — 나누기는 Claude가 스스로
            body = open(os.path.join(rep["dir"], rep["files"][0][0]), encoding="utf-8").read()
            self.assertIn("스스로 확실히 할 수 있는 양만큼 묶음으로 나눠", body)
            self.assertIn("이미 `{종목코드}.json`이 있는 회사는 건너뛰고", body)
            self.assertIn("150. 300149 (300149)", body)
            rep2 = hanjang.save_requests(conn, codes[:5], P, "new")                # 같은 날 다시 → 덮어쓰지 않고 (2)
            self.assertNotEqual(rep2["files"][0][0], rep["files"][0][0])
            self.assertEqual(len(os.listdir(rep["dir"])), 2)
            self.assertEqual({n: open(os.path.join(f, n), "rb").read() for n in os.listdir(f) if n != "_앱요청"}, before)
            self.assertEqual(hanjang.sync_folder(conn)["changed"], 0)              # 요청 파일은 읽어 들이지 않음
            pl = hanjang.payload(conn, "222222", P)
            self.assertIn("1", {str(k) for k in (pl["facts"] or {}).get("nodes", {})})
            self.assertEqual(pl["db_not_in_claude"], [])
            conn.close()

    def _nv_env(self, d):
        """네이버 시험 공통: 키·폴더·상태를 임시로"""
        from unittest import mock
        from analyzer.collectors import news
        for p in (mock.patch.object(config, "DATA_DIR", d), mock.patch.dict(os.environ, {"NAVER_CLIENT_ID": "myid", "NAVER_CLIENT_SECRET": "sec"}),
                  mock.patch.dict(news._GOOGLE, {"pause_until": None, "last": 0.0}), mock.patch.dict(news._NAVER_BAD, {}, clear=True),
                  mock.patch.dict(news._NAVER, {"kind": {}, "pause_until": 0.0, "last": 0.0}), mock.patch.object(news.time, "sleep", lambda s: None)):
            p.start(); self.addCleanup(p.stop)
        return news

    def test_naver_hub_then_dev_key(self):
        """API HUB 키를 먼저, 401이면 개발자센터 방식 · 둘 다 401이면 거절로 하루 쉼 · 403은 권한 안내 · 하루 상한"""
        import datetime as dt, io, urllib.error
        from unittest import mock
        with tempfile.TemporaryDirectory() as d:
            news = self._nv_env(d)
            codes, calls = {"hub": 200, "dev": 200}, []
            body = json.dumps({"total": 1, "items": [{"title": "<b>가</b> 증설", "originallink": "https://www.a.co.kr/1", "link": "https://n.news.naver.com/1",
                                                       "description": "본문", "pubDate": "Mon, 28 Dec 2026 02:00:00 +0900"}]})
            def op(req, timeout=30):
                kind = "hub" if "naverapihub.apigw.ntruss.com/search/v1/news?" in req.full_url else "dev"
                h = {k.lower(): v for k, v in req.header_items()}
                calls.append((kind, h.get("x-ncp-apigw-api-key-id"), h.get("x-ncp-apigw-api-key"), h.get("x-naver-client-id")))
                if codes[kind] != 200:
                    raise urllib.error.HTTPError(req.full_url, codes[kind], "x", {}, io.BytesIO(b'{"error":{"errorCode":"200"}}'))
                return mock.MagicMock(__enter__=lambda s: mock.MagicMock(read=lambda: body.encode()), __exit__=lambda *a: False)
            since = dt.date(2026, 12, 20)
            with mock.patch("urllib.request.urlopen", op):
                n, items = news.naver("가", since)
                self.assertEqual(calls, [("hub", "myid", "sec", None)])
                self.assertEqual(items, [{"published": "2026-12-28", "title": "가 증설", "link": "https://n.news.naver.com/1", "press": "a.co.kr"}])
                news._NAVER["kind"].clear(); calls.clear(); codes["hub"] = 401            # 예전 개발자센터 키
                news.naver("가", since); news.naver("가", since)
                self.assertEqual([c[0] for c in calls], ["hub", "dev", "dev"])               # 방식은 한 번만 가림
                news._NAVER["kind"].clear(); codes["dev"] = 401
                with self.assertRaises(news.NaverAuthError) as cm:
                    news.naver("가", since)
                self.assertIn("401", str(cm.exception)); self.assertNotIn("sec", str(cm.exception)); self.assertNotIn("myid", str(cm.exception))
                self.assertIsNone(news.naver_key()); self.assertFalse(news.naver_ready()); self.assertIn("401", news.naver_problem())
                k = ("myid", "sec"); news._NAVER_BAD[k] = (news._NAVER_BAD[k][0], news._NAVER_BAD[k][1] - 90000)
                self.assertTrue(news.naver_ready())                                       # 하루 지나면 다시 확인
                codes["hub"] = 403; calls.clear()
                with self.assertRaises(news.NaverAuthError) as cm:
                    news.naver("가", since)
                self.assertIn("API HUB", str(cm.exception)); self.assertEqual(len(calls), 1)
                news._NAVER_BAD.clear(); codes["hub"] = 200; calls.clear()
                with mock.patch.object(news, "NAVER_DAILY_MAX", news.naver_used()):
                    self.assertFalse(news.naver_ready()); self.assertRaises(news.NewsUnavailable, news.naver, "가", since)
                self.assertEqual(calls, [])

    def test_naver_backup_only_while_google_blocked(self):
        """구글이 막힌 동안만 네이버로 보충 · 구글이 풀리면 같은 기간을 다시 받음 · 20일 뒤 삭제 · 요청문·판정·학습에서 제외"""
        import datetime as _dt
        from unittest import mock
        from analyzer import collectlock, hanjang, research, segments, server, sourcehealth
        day = lambda k: (_dt.date.today() - _dt.timedelta(days=k)).isoformat()
        with tempfile.TemporaryDirectory() as d:
            news = self._nv_env(d); path = os.path.join(d, "t.db"); real = db.connect; conn = real(path)
            p = mock.patch.object(segments, "groups", lambda c, code: (None, [], None)); p.start(); self.addCleanup(p.stop)
            for c in ("000010", "000020"):
                db.ensure_company(conn, c, "가" if c == "000010" else "나"); collectlock.mark_done(conn, c, "t")
                for src in ("dart_disclosures", "consensus"):
                    db.log_fetch(conn, src, c, c, True, 1)
                conn.execute("INSERT INTO fetch_log(source,key,stock_code,fetched_at,ok,n_items) VALUES ('news',?,?,?,1,3)", (c, c, day(5) + " 09:00:00"))
            conn.commit()
            nv, g = [], []
            def fnv(q, since, key=None, max_pages=5):
                nv.append((q, since.isoformat()))
                return 1, [{"published": day(1), "title": q + " 수주 소식", "link": "l", "press": "p"}, {"published": day(2), "title": q + " 네이버만", "link": "l", "press": "p"}]
            def fg(q, since, until=None):
                g.append((q, since.isoformat())); return 1, [{"published": day(1), "title": q + " 수주 소식", "link": "g", "press": "p"}]
            server.COLLECTOR.clear(); server.COLLECTOR.update(state="시작 전")
            with mock.patch.object(db, "connect", lambda p=None, timeout=30: real(path)), mock.patch.object(news, "naver", fnv), mock.patch.object(news, "google", fg):
                news._set_pause(_dt.datetime.now() + _dt.timedelta(minutes=30))
                self.assertEqual(server.collector_round(), 2)
                self.assertEqual((nv, g), ([("가", day(12)), ("나", day(12))], []))
                st = collectlock.company_status(conn)["000010"]
                self.assertNotIn("뉴스", st["due"]); self.assertTrue(st["news"].startswith(day(0)))
                self.assertIn("2곳은 네이버로 보충함", server.COLLECTOR["why"])
                self.assertEqual(server.collector_round(), 0); self.assertEqual(len(nv), 2)      # 되풀이하지 않음
                self.assertEqual(hanjang.evidence_pool(conn, "000010")[1], [])                  # 노드 판정·학습·조사 요청문
                self.assertNotIn("수주", " ".join(research._news(conn, "000010", day(90))))        # Claude 요청문
                self.assertEqual(segments.news_flow(conn, "000010", "가", day(90))["total"], 2)   # 화면 L에는 보임
                os.remove(news._pause_path()); news._GOOGLE["pause_until"] = None
                self.assertEqual(server.collector_round(), 2)                                  # 풀리면 구글로 같은 기간을 다시
                self.assertEqual(g, [("가", day(12)), ("나", day(12))]); self.assertEqual(len(nv), 2)
                self.assertEqual(server.COLLECTOR["why"], "갱신 필요한 회사 없음")
                self.assertIn("수주", " ".join(research._news(conn, "000010", day(90))))
                self.assertEqual(db.purge_naver(conn), 0)
                conn.execute("UPDATE news SET collected_at=?", (day(21) + " 00:00:00",)); conn.commit()
                self.assertEqual(db.purge_naver(conn), 2)                                      # 네이버만 있던 기사만 지움
                self.assertEqual([r["title"] for r in conn.execute("SELECT title FROM news ORDER BY 1")], ["가 수주 소식", "나 수주 소식"])
            row = next(r for r in sourcehealth.status(conn)["rows"] if r["name"] == "네이버 뉴스(보조)")
            self.assertEqual((row["ok1"], row["n1"], row["alarm"]), (2, 2, None))
            conn.close()

    def test_refetch_forces_only_chosen_sources(self):
        from unittest import mock
        with tempfile.TemporaryDirectory() as d:
            conn = db.connect(os.path.join(d, "t.db"))
            db.log_fetch(conn, "news", "123456", "123456", True, 5)
            db.log_fetch(conn, "consensus", "123456", "123456", True, 3)
            self.assertTrue(db.fetched_recently(conn, "news", "123456", 3, ok_only=True))
            seen = {}
            def fake_analyze(code, base_year=None, conn=None, **kw):
                seen["news"] = db.fetched_recently(conn, "news", code, 3, ok_only=True)
                seen["consensus"] = db.fetched_recently(conn, "consensus", code, 7, ok_only=True)
                db.log_fetch(conn, "news", code, code, True, 9)
            with mock.patch.object(pipeline, "analyze", fake_analyze):
                res = pipeline.refetch("123456", ["news"], conn=conn)
            self.assertEqual(seen, {"news": False, "consensus": True})          # 고른 출처만 기간 무시
            self.assertEqual(res, {"news": {"ok": True, "n": 9, "note": ""}})
            self.assertEqual(db.FORCE, set())                                   # 끝나면 원래대로
            self.assertTrue(db.fetched_recently(conn, "news", "123456", 3, ok_only=True))
            with self.assertRaises(ValueError):
                pipeline.refetch("123456", ["parse"], conn=conn)
            conn.close()

    def test_payload_cache_and_timing(self):
        from analyzer import pcache
        pcache.clear()
        with tempfile.TemporaryDirectory() as d:
            conn = db.connect(os.path.join(d, "t.db"))
            db.ensure_company(conn, "123456", "가짜")
            calls = []
            fn = lambda: calls.append(1) or len(calls)
            s1 = pcache.signature(conn)
            self.assertEqual(pcache.get("x", 2026, fn, s1), (1, False))
            self.assertEqual(pcache.get("x", 2026, fn, pcache.signature(conn)), (1, True))      # 그대로면 저장본
            conn.execute("INSERT INTO validation (stock_code, check_no) VALUES ('123456', 1)")     # 화면 열 때 쓰는 표는 무시
            conn.commit()
            self.assertEqual(pcache.get("x", 2026, fn, pcache.signature(conn)), (1, True))
            db.log_fetch(conn, "news", "123456", "123456", True, 1)                                # 수집하면 새로 계산
            self.assertEqual(pcache.get("x", 2026, fn, pcache.signature(conn)), (2, False))
            db.log_fetch(conn, "news", "123456", "123456", True, 1)
            with pcache.batch():                                                                   # 전체 갱신 중엔 묵은 값 허용
                self.assertEqual(pcache.get("x", 2026, fn, pcache.signature(conn)), (2, True))
            self.assertEqual(pcache.get("x", 2026, fn, pcache.signature(conn)), (3, False))       # 끝나면 비움
            db.timing_start()
            db.log_fetch(conn, "price", "123456", "123456", True, 1)
            db.timing_mark("계산")
            tm = db.timing_end()
            self.assertEqual(set(tm), {"price", "계산"})
            conn.close()
        pcache.clear()

    def test_raw_file_parse_memo(self):
        import zipfile, time as _t
        from unittest import mock
        from analyzer import value5
        value5._MEMO.clear()
        with tempfile.TemporaryDirectory() as d, mock.patch.object(config, "DATA_DIR", d):
            os.makedirs(os.path.join(d, "raw", "123456"))
            zp = os.path.join(d, "raw", "123456", "xbrl_1.zip")
            with zipfile.ZipFile(zp, "w") as z:
                z.writestr("a.xbrl", "<x/>")
            n = {"c": 0}
            def fake(xml):
                n["c"] += 1
                return {2025: {"land": 1.0}}
            with mock.patch.object(value5, "notes_from_xml", fake):
                a = value5.notes_by_year("123456")
                a[2025]["land"] = 99                                   # 받은 값을 고쳐도 저장본은 그대로
                b = value5.notes_by_year("123456")
                self.assertEqual(n["c"], 1)                            # 두 번째는 다시 읽지 않음
                self.assertEqual(b[2025]["land"], 1.0)
                _t.sleep(0.01)
                with zipfile.ZipFile(zp, "w") as z:                   # 파일이 바뀌면 다시 읽음
                    z.writestr("a.xbrl", "<x>새것</x>")
                value5.notes_by_year("123456")
                self.assertEqual(n["c"], 2)
                value5._MEMO.clear()                                    # 앱을 다시 켠 것처럼: 디스크 저장본을 씀
                c = value5.notes_by_year("123456")
                self.assertEqual(n["c"], 2)
                self.assertEqual(c, {2025: {"land": 1.0}})                 # 연도는 숫자 그대로
                self.assertTrue(os.path.exists(os.path.join(d, "cache", "notes2_123456.json")))
        value5._MEMO.clear()

    def test_warm_after_quiet_minute(self):
        from unittest import mock
        from analyzer import pcache, server, report as _r
        pcache.clear()
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "t.db")
            conn = db.connect(path)
            db.ensure_company(conn, "123456", "가짜")
            conn.execute("CREATE TABLE IF NOT EXISTS zz_empty (a)")                 # 빈 표는 서명에 안 들어감
            conn.commit()
            s1 = pcache.signature(conn)
            conn.execute("CREATE TABLE IF NOT EXISTS zz_empty2 (a)")
            conn.commit()
            self.assertEqual(s1, pcache.signature(conn))
            called = []
            def fake_payload(c, code, by=None, **kw):
                called.append(code)
                pcache.get("x", None, lambda: 1, pcache.signature(c))
            from analyzer import market, sourcehealth
            with mock.patch.object(db, "connect", lambda p=None: sqlite3_connect(path)), mock.patch.object(_r, "payload", fake_payload), \
                    mock.patch.object(sourcehealth, "run_canary", lambda c, force=False: {}), \
                    mock.patch.object(market, "refresh", lambda c=None, force=False, now=None: {}):
                st = {}
                self.assertFalse(server.warm_once(st))          # 처음 본 서명 → 1분 더 지켜봄
                self.assertTrue(server.warm_once(st))           # 그대로 → 미리 계산
                self.assertFalse(server.warm_once(st))          # 이미 계산됨
                c2 = sqlite3_connect(path); db.log_fetch(c2, "news", "123456", "123456", True, 1); c2.close()
                self.assertFalse(server.warm_once(st))          # 바뀐 직후엔 기다림
                with server.JOB_LOCK:
                    server.JOB["running"] = True
                try:
                    self.assertFalse(server.warm_once(st))      # 갱신 중엔 안 함
                finally:
                    with server.JOB_LOCK:
                        server.JOB["running"] = False
            self.assertEqual(called, ["123456"])
            conn.close()
        pcache.clear()

    def test_collect_lock_and_done_today(self):
        import time as _t
        from unittest import mock
        from analyzer import collectlock
        with tempfile.TemporaryDirectory() as d, mock.patch.object(config, "DATA_DIR", d):
            self.assertTrue(collectlock.acquire("background", total=3))
            self.assertFalse(collectlock.acquire("server"))                    # 살아 있는 잠금이 있으면 못 가져감
            self.assertEqual(collectlock.status()["who"], "background")
            self.assertTrue(collectlock.heartbeat(current="가짜(123456)", done=1))
            with open(collectlock.lock_path(), encoding="utf-8") as f:       # 3분 넘게 신호 없음 = 죽은 잠금
                st = json.load(f)
            st["heartbeat"] = _t.time() - 400
            with open(collectlock.lock_path(), "w", encoding="utf-8") as f:
                json.dump(dict(st, pid=-1), f)
            self.assertIsNone(collectlock.status())
            self.assertTrue(collectlock.acquire("server"))                     # 죽은 잠금은 치우고 가져감
            collectlock.release()
            self.assertIsNone(collectlock.status())
            conn = db.connect(os.path.join(d, "t.db"))
            collectlock.mark_done(conn, "111111", "백그라운드")
            self.assertEqual(list(collectlock.done_today(conn)), ["111111"])
            self.assertEqual(collectlock.todo_order(conn, [("111111", "a"), ("222222", "b")]), [("222222", "b")])
            conn.execute("UPDATE collect_done SET day='2000-01-01'")
            self.assertEqual(len(collectlock.todo_order(conn, ["111111", "222222"])), 2)
            conn.close()

    def test_background_collect_resumes(self):
        from unittest import mock
        from analyzer import __main__ as M, collectlock
        with tempfile.TemporaryDirectory() as d, mock.patch.object(config, "DATA_DIR", d):
            path = os.path.join(d, "t.db")
            conn = db.connect(path)
            for c in ("111111", "222222", "333333"):
                db.ensure_company(conn, c, "회사" + c)
            conn.close()
            done, cut = [], {"once": True}
            def fake(code, by=None, quiet=False, **kw):
                if code == "222222" and cut["once"]:
                    cut["once"] = False
                    raise SystemExit("PC 꺼짐")              # 두 번째 곳에서 끊김(처음 한 번)
                done.append(code)
            real = db.connect
            with mock.patch.object(db, "connect", lambda p=None: real(path)), mock.patch.object(M, "do_analyze", fake):
                with self.assertRaises(SystemExit):
                    M.background_collect()
                self.assertIsNone(collectlock.status() if collectlock.mine() else None)
                first = list(done)
                M.background_collect()                       # 다시 켬 → 오늘 받은 곳은 건너뛰고 이어서
                self.assertEqual(sorted(done), ["111111", "222222", "333333"])
                self.assertEqual(len(done), 3)
                done.clear()
                M.background_collect()                       # 오늘 모두 받았으면 아무것도 안 함
                self.assertEqual(done, [])
                self.assertEqual(first, ["111111"])         # 끊기기 전 받은 곳은 다시 안 받음
            self.assertIsNone(collectlock.status())         # 끝나면 잠금 풀림

    def test_company_status_due(self):
        import datetime as dtm
        from unittest import mock
        from analyzer import collectlock
        from analyzer.collectors import dart as _dart
        with tempfile.TemporaryDirectory() as d:
            conn = db.connect(os.path.join(d, "t.db"))
            db.ensure_company(conn, "111111", "가")
            db.ensure_company(conn, "222222", "나")
            ins = lambda src, key, code, t, ok=1, n=5: conn.execute(
                "INSERT INTO fetch_log(source,key,stock_code,fetched_at,ok,n_items) VALUES (?,?,?,?,?,?)", (src, key, code, t, ok, n))
            ins("dart_disclosures", "111111", "111111", "2026-11-23 07:00:00")
            ins("news", "111111", "111111", "2026-11-21 07:00:00")        # 2일 전 → 기한(3일) 안
            ins("consensus", "111111", "111111", "2026-11-17 07:00:00")   # 6일 전 → 기한(7일) 안
            ins("news", "222222", "222222", "2026-11-19 07:00:00")        # 4일 전 → 갱신 필요
            ins("consensus", "222222", "222222", "2026-11-22 07:00:00", ok=0, n=0)   # 실패는 받은 것으로 안 침
            ins("price", "111111:asof", "111111", "2026-11-23 09:00:00", n=250)
            conn.commit()
            with mock.patch.object(_dart, "has_key", lambda: True):
                st = collectlock.company_status(conn, dtm.date(2026, 11, 23))
            self.assertEqual(st["111111"]["due"], [])
            self.assertEqual(st["111111"]["price"], "2026-11-23 09:00:00")
            self.assertEqual(st["222222"]["due"], ["공시", "뉴스", "컨센서스"])
            with mock.patch.object(_dart, "has_key", lambda: False):        # DART 키가 없으면 공시는 따지지 않음
                st = collectlock.company_status(conn, dtm.date(2026, 11, 23))
            self.assertEqual(st["222222"]["due"], ["뉴스", "컨센서스"])
            self.assertTrue(st["222222"]["disc_na"])
            conn.close()

    def test_fnguide_new_page_and_no_estimates(self):
        from analyzer.collectors import fnguide
        page = """snapshot.init({ cmp_cd: '123456',
                 perforTrend: {"data":[{"NAME":"매출액","LVL":1,"VAL1":"100","VAL2":"110","VAL3":"120","VAL4":"130"},
                   {"NAME":"영업이익","LVL":1,"VAL1":"10","VAL2":"11","VAL3":"12","VAL4":"13"},
                   {"NAME":"당기순이익(지배)","LVL":1,"VAL3":"9","VAL4":"10"},
                   {"NAME":"자본총계(지배)","LVL":1,"VAL3":"90","VAL4":"110"},{"NAME":"자본총계","LVL":1,"VAL4":"120"},
                   {"NAME":"부채총계","LVL":1,"VAL4":"60"},{"NAME":"EPS","UNIT":"(원)","LVL":1,"VAL4":"1,000"},{"NAME":"BPS","UNIT":"(원)","LVL":1,"VAL4":"11000"}],
                 "header":[{"YYMM":"2023/12","EP_CHK":" ","CD":"VAL1"},{"YYMM":"2024/12","EP_CHK":" ","CD":"VAL2"},{"YYMM":"2025/12","EP_CHK":" ","CD":"VAL3"},{"YYMM":"2026/12","EP_CHK":"E","CD":"VAL4"}]},
                 perforTrendChart: {}"""
        it = {(i["metric"], i["target_year"]): i["value"] for i in fnguide.parse(page)}
        self.assertEqual(it[("revenue", 2026)], 130.0)
        self.assertAlmostEqual(it[("op_margin", 2026)], 10.0)
        self.assertAlmostEqual(it[("roe", 2026)], 10.0)          # 10 ÷ 평균(90, 110)
        self.assertAlmostEqual(it[("debt_ratio", 2026)], 50.0)
        self.assertEqual(it[("eps", 2026)], 1000.0)
        self.assertNotIn(("revenue", 2025), it)                  # 실적 열은 넣지 않음
        with self.assertRaises(fnguide.ConsensusUnavailable):
            fnguide.parse(page.replace('"EP_CHK":"E"', '"EP_CHK":" "'))

    def test_calib_learns_and_validates_by_company(self):
        import random
        from analyzer import hj_calib as H
        rnd = random.Random(1)
        rows = []
        for c in range(60):
            for k in range(3):
                s = rnd.uniform(-2, 2)
                y = "우호" if s > 0.7 else "역풍" if s < -0.7 else "중립"
                f = {"main": k == 0, "share_pct": 40, "structural": s, "disc_pos": 0, "disc_neg": 0, "news_pos": 1, "news_neg": 1,
                     "n_news": 5, "trigger_hit": None, "kind_i": "사업부", "name": "노드"}
                rows.append({"code": f"{c:06d}", "x": H.features(f, {}), "text": "노드 소식", "y": y, "rule": "중립",
                             "kind": "사업부", "main": k == 0, "valid": True, "name": "노드"})
        r = H.evaluate(rows)
        self.assertGreater(r["methods"]["새 모델(배운 무게)"]["rate"], 0.8)          # 세계 흐름 점수로 판정이 갈리는 규칙을 배움
        self.assertLess(r["methods"]["지금 규칙 판정"]["rate"], 0.6)
        for tr, te in H._folds(rows):                                                  # 같은 회사가 배우기·맞히기에 함께 들어가지 않음
            self.assertFalse({x["code"] for x in tr} & {x["code"] for x in te})
        self.assertIn("우호", H.importance(rows))

    def test_nb_multinomial_not_biased_to_rare_label(self):
        from analyzer import hj_learn
        rows = [("우호", f"수요 증가 증설 소식{i}", f"{i:06d}") for i in range(60)] + \
               [("중립", f"보합 유지 소식{i}", f"{i:06d}") for i in range(60)] + \
               [("씨앗", f"개발 샘플 소식{i}", f"{i:06d}") for i in range(4)]
        m = hj_learn.train_rows(rows)
        p, _ = hj_learn.predict(m, "증설 소식 공장")                   # 처음 보는 낱말(공장)이 섞여도 드문 '씨앗'으로 쏠리지 않음
        self.assertEqual(max(p, key=p.get), "우호")
        self.assertLess(p["씨앗"], 0.2)

    def test_page_opens_while_db_busy(self):
        import sqlite3
        from analyzer import report
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "t.db")
            c = db.connect(path)
            pipeline.import_seed(c, "086900", 2026)
            report.payload(c, "086900", 2026)                          # 표·색인 모두 만들어 둠
            c.close()
            busy = sqlite3.connect(path, timeout=30)
            busy.execute("BEGIN IMMEDIATE")                             # 다른 프로그램(백그라운드 수집)이 쓰는 중
            busy.execute("INSERT INTO fetch_log(source,key,stock_code,fetched_at,ok,n_items) VALUES ('x','x','x','2026',1,1)")
            try:
                c2 = db.connect(path, timeout=0.5)
                d2 = report.payload(c2, "086900", 2026)                # 예전: database is locked → 빈 화면
                self.assertEqual(d2["company"]["code"], "086900")
                self.assertEqual(c2.execute("PRAGMA journal_mode").fetchone()[0].lower(), "wal")
                c2.close()
            finally:
                busy.rollback(); busy.close()

    def test_cache_reused_while_collecting(self):
        from unittest import mock
        from analyzer import pcache, collectlock
        pcache.clear()
        with tempfile.TemporaryDirectory() as d, mock.patch.object(config, "DATA_DIR", d):
            conn = db.connect(os.path.join(d, "t.db"))
            n = {"c": 0}
            fn = lambda: n.__setitem__("c", n["c"] + 1) or n["c"]
            pcache.get("x", 1, fn, pcache.signature(conn))
            db.log_fetch(conn, "news", "a", "a", True, 1)                        # 자료가 바뀜
            self.assertEqual(pcache.get("x", 1, fn, pcache.signature(conn)), (2, False))   # 수집 안 할 땐 새로 계산
            self.assertTrue(collectlock.acquire("background", total=10))
            try:
                db.log_fetch(conn, "news", "a", "a", True, 1)
                self.assertEqual(pcache.get("x", 1, fn, pcache.signature(conn)), (2, "수집 중"))   # 수집 중엔 10분 안 저장본
            finally:
                collectlock.release()
            conn.close()
        pcache.clear()

    def test_background_keeps_turn_and_resumes(self):
        import threading, time as _t, json as _j
        from unittest import mock
        from analyzer import __main__ as M, collectlock
        with tempfile.TemporaryDirectory() as d, mock.patch.object(config, "DATA_DIR", d), \
                mock.patch.object(collectlock, "STALE_SEC", 1):
            path = os.path.join(d, "t.db")
            conn = db.connect(path)
            for c in ("111111", "222222", "333333", "444444"):
                db.ensure_company(conn, c, "회사" + c)
            conn.close()
            done = []
            def fake(code, by=None, quiet=False, **kw):
                if code == "111111":
                    _t.sleep(2.5)                               # 오래 걸리는 회사(잠금 기한 1초보다 김)
                    self.assertFalse(collectlock.acquire("server", kind="ROA 준비"))   # 그 사이 다른 쪽이 차례를 못 가져감
                if code == "222222":                            # 다른 쪽이 차례를 가져간 상황(예: 오래 잠든 뒤)
                    with open(collectlock.lock_path(), "w", encoding="utf-8") as f:
                        _j.dump({"who": "server", "pid": -5, "heartbeat": _t.time()}, f)
                    lp = collectlock.lock_path()
                    threading.Timer(0.6, lambda: os.path.exists(lp) and os.remove(lp)).start()   # 다른 쪽이 끝남
                done.append(code)
            real = db.connect
            class FastKA(collectlock.keepalive):
                def __init__(self, every=0.2):
                    super().__init__(every)
            with mock.patch.object(db, "connect", lambda p=None, timeout=30: real(path)), mock.patch.object(M, "do_analyze", fake), \
                    mock.patch.object(collectlock, "keepalive", FastKA):
                M.background_collect(poll=0.2)
            self.assertEqual(sorted(done), ["111111", "222222", "333333", "444444"])   # 차례를 넘겨준 뒤에도 이어서 끝까지
            self.assertIsNone(collectlock.status())

    def test_kiwoom_pause_after_ip_reject(self):
        """8050이면 30분 쉬고 한 번만 확인, 쉬는 중은 실패로 기록하지 않음, 직접 다시 받기는 바로 부름(2026-12-25)"""
        from unittest import mock
        from analyzer import kiwoom_store, sourcehealth
        from analyzer.collectors import kiwoom
        n, st, clock = {"c": 0}, {"bad": True}, {"t": 1_800_000_000.0}
        def run(args, timeout=90):
            n["c"] += 1
            if st["bad"]:
                raise kiwoom.KiwoomUnavailable("단말기 인증에 실패했습니다 (8050): IP가 등록되지 않았습니다")
            return {"stk_nm": "x"}
        with tempfile.TemporaryDirectory() as d, mock.patch.object(config, "DATA_DIR", d), mock.patch.object(kiwoom, "_run", run), \
                mock.patch.object(kiwoom, "find_cli", lambda: "cli"), mock.patch.object(kiwoom.time, "time", lambda: clock["t"]), \
                mock.patch.dict(kiwoom._P, {"until": 0.0}):
            conn = db.connect(os.path.join(d, "t.db"))
            for c in ("000010", "000020", "000030"):
                kiwoom_store.collect(conn, c)
            self.assertEqual(n["c"], 1)                                                    # 예전에는 6번
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM fetch_log WHERE ok=0").fetchone()[0], 1)
            kiwoom._P["until"] = 0.0                                                       # 다른 프로그램도 파일을 보고 쉼
            self.assertRaises(kiwoom.KiwoomPaused, kiwoom.stock_info, "000010")
            with mock.patch.object(db, "FORCE", {"kiwoom_info"}):
                with self.assertRaises(kiwoom.KiwoomUnavailable) as cm:
                    kiwoom.stock_info("000010")
                self.assertNotIsInstance(cm.exception, kiwoom.KiwoomPaused)
            self.assertEqual(n["c"], 2)
            clock["t"] += 31 * 60; st["bad"] = False
            kiwoom.stock_info("000010")                                                    # 확인 한 번 → 성공 → 계속
            self.assertIsNone(kiwoom.paused_until()); self.assertFalse(os.path.exists(kiwoom._pause_path()))
            kiwoom.stock_info("000020"); self.assertEqual(n["c"], 4)
            # 다른 오류(예: 종목코드 058050)는 쉬지 않음
            with mock.patch.object(kiwoom, "_run", mock.Mock(side_effect=kiwoom.KiwoomUnavailable("시간 초과 058050"))):
                self.assertRaises(kiwoom.KiwoomUnavailable, kiwoom.stock_info, "058050")
            self.assertIsNone(kiwoom.paused_until())
            # 시험 수집: 쉬는 중이면 네이버로
            kiwoom._set_pause()
            from analyzer.collectors import fnguide, news, prices, wisereport
            with mock.patch.object(prices, "fetch_naver_daily", lambda *a, **k: {"rows": [1]}), mock.patch.object(wisereport, "fetch", lambda c: (0, [1])), \
                    mock.patch.object(fnguide, "fetch_highlight", lambda c: (0, [1])), mock.patch.object(fnguide, "fetch", lambda c: (0, [1])), \
                    mock.patch.object(news, "fetch", lambda *a: (0, 0, [1])):
                self.assertTrue(sourcehealth.run_canary(conn)["주가(키움·네이버)"])
            conn.close()

    def test_kiwoom_ip_alarm_only_while_blocked(self):
        import datetime as dtm
        from unittest import mock
        from analyzer import sourcehealth as SH
        now = dtm.datetime(2026, 12, 25, 13, 30)
        def run(recs):
            with tempfile.TemporaryDirectory() as d, mock.patch.object(config, "DATA_DIR", d):
                conn = db.connect(os.path.join(d, "t.db"))
                for h, ok, note in recs:
                    conn.execute("INSERT INTO fetch_log(source,key,fetched_at,ok,note) VALUES ('kiwoom_info','x',?,?,?)",
                                 ((now - dtm.timedelta(hours=h)).strftime("%Y-%m-%d %H:%M:%S"), ok, note))
                conn.commit()
                r = next(x for x in SH.status(conn, now)["rows"] if x["name"] == SH.KIWOOM)
                conn.close()
                return r
        ip = "단말기 인증에 실패했습니다 (8050)"
        r = run([(14, 0, ip)] * 546 + [(1, 1, None)] * 136)                        # 사용자 화면(136/682): 지금은 정상
        self.assertEqual((r["ok1"], r["n1"]), (136, 682)); self.assertIsNone(r["alarm"]); self.assertIn("지금은 정상", r["info"])
        r = run([(9, 1, None)] * 100 + [(h, 0, ip) for h in (3, 2, 1)])              # 계속 막힘
        self.assertIn("IP 문제(8050)로 막힘", r["alarm"])
        r = run([(9, 1, None)] * 100 + [(1, 0, ip)])
        self.assertIsNone(r["alarm"]); self.assertIn("30분마다", r["info"])
        r = run([(9, 0, ip)] * 5 + [(2, 0, "시간 초과")] * 5 + [(1, 1, None)])        # 다른 원인의 실패는 그대로 경보
        self.assertIn("1/6", r["alarm"])
        r = run([(1, 1, None)] * 5)
        self.assertIsNone(r["alarm"]); self.assertIsNone(r["info"])

    def test_market_post_errors_are_reported(self):
        """[지금 다시 받기]·파일 가져오기에서 오류가 나도 연결을 끊지 않고 이유를 보냄(2026-12-25)"""
        import json as _j, threading, urllib.error, urllib.request
        from unittest import mock
        from analyzer import market, server
        def bad(e):
            def f(*a, **k):
                raise e
            return f
        with tempfile.TemporaryDirectory() as d, mock.patch.object(config, "DATA_DIR", d), mock.patch.object(config, "DB_PATH", os.path.join(d, "t.db")):
            s = server.Server(("127.0.0.1", 0), server.H)
            threading.Thread(target=s.serve_forever, daemon=True).start()
            op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            def post(path, data=b""):
                try:
                    with op.open(urllib.request.Request(f"http://127.0.0.1:{s.server_address[1]}{path}", method="POST", data=data), timeout=10) as r:
                        return r.status, _j.loads(r.read())
                except urllib.error.HTTPError as e:
                    with e:
                        return e.code, _j.loads(e.read())
            try:
                with mock.patch.object(market, "refresh", bad(PermissionError(13, "x"))):
                    c, j = post("/api/market/refresh")
                    self.assertEqual(c, 500); self.assertIn("다른 프로그램이 쓰는 중", j["error"]); self.assertIn("PermissionError", j["error"])
                with mock.patch.object(market, "import_krx", bad(ValueError("표 형식"))):
                    self.assertEqual(post("/api/market/import?name=a.csv", b"abc"), (500, {"error": "ValueError: 표 형식"}))
                with mock.patch.object(market, "refresh", lambda *a, **k: {"ecos": "성공 1건"}):
                    self.assertEqual(post("/api/market/refresh"), (200, {"result": {"ecos": "성공 1건"}}))
            finally:
                s.shutdown(); s.server_close()

    def test_source_market_judged_per_source(self):
        """시장 온도 경보(2026-12-24): 네 출처를 합쳐 세지 않고 따로 판정, 문제인 출처 이름을 적음"""
        import datetime as dtm
        from analyzer import sourcehealth as SH
        now = dtm.datetime(2026, 12, 24, 23, 50)
        def run(recs):
            with tempfile.TemporaryDirectory() as d:
                conn = db.connect(os.path.join(d, "t.db"))
                for src, h, ok in recs:
                    conn.execute("INSERT INTO fetch_log(source,key,fetched_at,ok,note) VALUES (?,?,?,?,?)",
                                 (src, "KOSPI", (now - dtm.timedelta(hours=h)).strftime("%Y-%m-%d %H:%M:%S"), ok, None if ok else "실패: DgError: 접속 실패: TimeoutError"))
                conn.commit()
                r = next(x for x in SH.status(conn, now)["rows"] if x["name"] == SH.MARKET)
                conn.close()
                return r
        E, F, G, K = "market_ecos", "market_fg", "market_dg", "market_krxapi"
        base = [(E, 14, 1), (F, 14, 1), (F, 13, 1)]
        r = run(base + [(G, 14, 1), (K, 14, 1)] + [(G, h, 0) for h in (9, 7, 5, 3)] + [(K, h, 0) for h in (7, 5, 3)])
        self.assertEqual((r["ok1"], r["n1"]), (5, 12))                       # 사용자 화면과 같은 5/12
        self.assertIsNone(r["alarm"])
        self.assertEqual({p["src"]: p["state"] for p in r["parts"]}, {E: "ok", F: "ok", G: "failing", K: "failing"})
        self.assertTrue(all(p["alt"] is None for p in r["parts"]))            # 둘 다 실패 중이면 '대신 받는 중'이라고 하지 않음
        r = run(base + [(G, h, 0) for h in (9, 7, 5)] + [(K, 6, 1)])         # 거래소가 대신 받음
        self.assertIsNone(r["alarm"]); self.assertEqual(next(p for p in r["parts"] if p["src"] == G)["alt"], "거래소 Open API(예비)")
        r = run(base + [(G, h, 0) for h in (9, 7, 5)] + [(K, h, 0) for h in (9, 7, 5)])   # 둘 다 막힘 → 경보
        self.assertIn("공공데이터포털 최근 24시간 3번 모두 실패", r["alarm"]); self.assertIn("공공데이터포털: ", r["last_fail"])
        r = run([(E, h, 0) for h in (6, 4, 2)] + [(F, h, 1) for h in range(1, 9)])        # 예전엔 묻히던 한 곳 고장
        self.assertIn("한국은행 ECOS", r["alarm"]); self.assertNotIn("FnGuide", r["alarm"])
        self.assertTrue(any(x.startswith("한국은행 ECOS: ") for x in r["diag"]))

    def test_market_datagokr_retry_and_krx_auth_once_a_day(self):
        import datetime as dt, urllib.error
        from unittest import mock
        from analyzer import market
        n = {"dg": 0, "krx": 0}
        class R:
            def read(s): return b'{"response":{"header":{"resultCode":"00"},"body":{"totalCount":0}}}'
            def __enter__(s): return s
            def __exit__(s, *a): return False
        def flaky(req, timeout=0):
            n["dg"] += 1
            if n["dg"] == 1:
                raise TimeoutError("read")
            return R()
        with mock.patch.object(market.urllib.request, "urlopen", flaky), mock.patch.object(market.time, "sleep"):
            self.assertEqual(market._dg_get("k", "https://x", {}), ([], 0))
        self.assertEqual(n["dg"], 2)
        def dead(req, timeout=0):
            raise TimeoutError("read")
        with mock.patch.object(market.urllib.request, "urlopen", dead), mock.patch.object(market.time, "sleep"):
            with self.assertRaises(market.DgError) as cm:
                market._dg_get("SECRET", "https://x", {})
        self.assertIn("TimeoutError", str(cm.exception)); self.assertNotIn("SECRET", str(cm.exception))
        def e401(req, timeout=0):
            n["dg"] += 1
            raise urllib.error.HTTPError("https://x", 401, "x", {}, None)
        n["dg"] = 0
        with mock.patch.object(market.urllib.request, "urlopen", e401):
            self.assertRaises(market.DgError, market._dg_get, "k", "https://x", {})
        self.assertEqual(n["dg"], 1)                                         # HTTP 오류는 다시 부르지 않음
        old = config.DATA_DIR
        config.DATA_DIR = tempfile.mkdtemp()
        try:
            def auth(key, day):
                n["krx"] += 1
                raise market.KrxApiError("인증 실패(401)")
            with mock.patch.object(market, "krx_api_key", lambda: "k"), mock.patch.object(market, "datagokr_key", lambda: None), \
                    mock.patch.object(market, "krx_api_day", auth), mock.patch.object(market, "eq_start", lambda *a: None):
                def go(day, h, force=False):
                    d = market.load()
                    if not force:
                        d.update(ecos_at=f"{day} 00:00:00", fg_at=f"{day} 00:00:00", ecos_keys=sorted(market.SERIES), ecos={k: {} for k in market.SERIES})
                    market.save(d)
                    market.refresh(None, now=dt.datetime.fromisoformat(f"{day} {h:02d}:00:00"))
                go("2026-12-24", 9); go("2026-12-24", 12); go("2026-12-24", 20)
                self.assertEqual(n["krx"], 1)
                go("2026-12-25", 9)
                self.assertEqual(n["krx"], 2)
        finally:
            config.DATA_DIR = old

    def test_source_health_alarms(self):
        import datetime as dtm
        from analyzer import sourcehealth
        with tempfile.TemporaryDirectory() as d:
            conn = db.connect(os.path.join(d, "t.db"))
            now = dtm.datetime(2026, 11, 26, 12, 0)
            t = lambda h: (now - dtm.timedelta(hours=h)).strftime("%Y-%m-%d %H:%M:%S")
            ins = lambda src, key, ok, note, h: conn.execute(
                "INSERT INTO fetch_log(source,key,stock_code,fetched_at,ok,n_items,note) VALUES (?,?,?,?,?,?,?)", (src, key, key[:6], t(h), ok, 1 if ok else 0, note))
            for i in range(4):                                             # FnGuide: 24시간 안에 4번 모두 실패
                ins("fg_highlight", f"10000{i}", 0, "HTTP 404", 1 + i)
            for i in range(6):                                             # WiseReport: 정상
                ins("consensus_src", f"20000{i}:WiseReport", 1, None, 2)
            ins("consensus_src", "200009:WiseReport", 0, "추정치(E) 열이 없음", 2)   # 자료가 원래 없음 → 실패로 안 셈
            ins("canary", "뉴스", 0, "ConnectionError", 3)                 # 시험 수집 실패
            conn.commit()
            st = sourcehealth.status(conn, now)
            al = {a["name"]: a["why"] for a in st["alarms"]}
            self.assertIn("FnGuide", al)
            self.assertIn("4번 모두 실패", al["FnGuide"])
            self.assertIn("뉴스", al)
            self.assertNotIn("WiseReport 컨센서스", al)
            self.assertFalse(st["offline"])
            w = next(r for r in st["rows"] if r["name"] == "WiseReport 컨센서스")
            self.assertEqual((w["ok1"], w["n1"]), (7, 7))
            conn.close()

    def test_cons_gap_signal(self):
        from analyzer import report
        vals = {("revenue", 2027): (1000, "WiseReport"), ("revenue_fg", 2027): (1080, "FnGuide 하이라이트"),
                ("op_income", 2027): (100, "WiseReport"), ("op_income_fg", 2027): (130, "FnGuide 하이라이트"),
                ("eps", 2027): (500, "WiseReport"), ("eps_fg", 2027): (540, "FnGuide 하이라이트")}
        g = {x["metric"]: x for x in report.cons_gap(lambda m, y: vals.get((m, y), (None, None)), 2027)}
        self.assertFalse(g["revenue"]["big"])                 # 매출 7.4% < 10%
        self.assertTrue(g["op_income"]["big"])                # 영업이익 23% > 15%
        self.assertFalse(g["eps"]["big"])                     # EPS 7.4% < 15%
        vals[("op_income", 2027)] = (100, "FnGuide")          # 주 컨센이 이미 FnGuide면 비교 안 함
        self.assertNotIn("op_income", {x["metric"] for x in report.cons_gap(lambda m, y: vals.get((m, y), (None, None)), 2027)})

    def test_server_collector_round(self):
        from unittest import mock
        from analyzer import server, collectlock
        with tempfile.TemporaryDirectory() as d, mock.patch.object(config, "DATA_DIR", d):
            path = os.path.join(d, "t.db")
            conn = db.connect(path)
            for c in ("111111", "222222", "333333"):
                db.ensure_company(conn, c, "회사" + c)
            conn.close()
            seen = []
            def fake_analyze(code, by=None, conn=None, **kw):
                seen.append(code)
                for src in ("dart_disclosures", "news", "consensus"):      # 받으면 기한 안으로 들어옴
                    db.log_fetch(conn, src, code, code, True, 1)
                return {"stats": {}}
            real = db.connect
            server.COLLECTOR.clear(); server.COLLECTOR.update(state="시작 전")
            with mock.patch.object(db, "connect", lambda p=None, timeout=30: real(path)), mock.patch.object(server.pipeline, "analyze", fake_analyze):
                self.assertEqual(server.collector_round(), 3)               # 갱신 필요 3곳 모두
                self.assertEqual(server.collector_round(), 0)               # 다 받았으면 쉼
                self.assertEqual(server.COLLECTOR["why"], "갱신 필요한 회사 없음")
                self.assertIsNone(collectlock.status())                      # 잠금 풀림
                c2 = real(path); c2.execute("UPDATE fetch_log SET fetched_at='2000-01-01 00:00:00'"); c2.execute("DELETE FROM collect_done"); c2.commit(); c2.close()
                with server.JOB_LOCK:
                    server.JOB["running"] = True
                try:
                    self.assertEqual(server.collector_round(), 0)           # 수동 갱신 중엔 양보
                finally:
                    with server.JOB_LOCK:
                        server.JOB["running"] = False
                self.assertTrue(collectlock.acquire("background", kind="백그라운드 수집"))   # 다른(작업 스케줄러) 수집이 돌면 기다림
                with mock.patch.object(collectlock, "status", lambda: {"kind": "백그라운드 수집", "done": 1, "total": 9, "pid": -1}):
                    with mock.patch.object(collectlock, "acquire", lambda *a, **k: False):
                        self.assertEqual(server.collector_round(), 0)
                self.assertIn("다른 수집", server.COLLECTOR["why"])
                collectlock.release()
            self.assertEqual(seen, ["111111", "222222", "333333"])

    def test_lan_password_and_network_rules(self):
        from analyzer import lan
        old = os.environ.get("APPDATA")
        os.environ["APPDATA"] = tempfile.mkdtemp()
        try:
            self.assertFalse(lan.enabled())
            for weak in ("12345", "12345678", "abcdefgh", "aaaaaaa1", "password1"):
                with self.assertRaises(ValueError):
                    lan.enable(weak)                       # 8자 미만·한 종류·너무 쉬움
            lan.enable("tablet123")
            self.assertTrue(lan.enabled())
            txt = open(lan.path(), encoding="utf-8").read()
            self.assertNotIn("tablet123", txt)             # 원문은 저장하지 않음
            self.assertTrue(lan.check_password("tablet123"))
            self.assertFalse(lan.check_password("tablet124"))
            tok = lan.login("192.168.0.20", "tablet123")
            self.assertTrue(lan.valid(tok))
            lan.logout(tok)
            self.assertFalse(lan.valid(tok))
            lan.disable()
            self.assertFalse(lan.enabled())
        finally:
            if old is None:
                os.environ.pop("APPDATA", None)
            else:
                os.environ["APPDATA"] = old
        for ip in ("192.168.0.20", "10.0.0.5", "172.20.1.1", "fe80::1"):
            self.assertTrue(lan.is_home_network(ip), ip)
        for ip in ("8.8.8.8", "211.234.1.1", "2001:4860::8888"):
            self.assertFalse(lan.is_home_network(ip), ip)   # 인터넷 쪽 주소는 비밀번호가 맞아도 받지 않음
        self.assertTrue(lan.is_local("127.0.0.1"))
        self.assertEqual(lan.cookie_token("a=1; __Host-ca_session=xyz; b=2"), "xyz")
        self.assertFalse(lan.allow_write())

    def test_lan_global_lockout(self):
        from analyzer import lan
        lan._global_fails[:] = []
        import time as _t
        lan._global_fails.extend([_t.time()] * lan.GLOBAL_MAX_FAIL)
        self.assertEqual(lan.locked_out("192.168.0.99"), "모든 기기")     # 기기를 바꿔 가며 시도해도 막힘
        lan._global_fails[:] = []
        self.assertIsNone(lan.locked_out("192.168.0.99"))

    def test_tls_cert_is_valid(self):
        import ssl
        from analyzer import tlscert
        old = os.environ.get("APPDATA")
        os.environ["APPDATA"] = tempfile.mkdtemp()
        try:
            cp, kp, new = tlscert.ensure(["192.168.0.10"])
            self.assertTrue(new)
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.load_cert_chain(cp, kp)                    # 키와 인증서가 짝이 맞고 형식이 올바름
            der = ssl.PEM_cert_to_DER_cert(open(cp).read())
            self.assertIn(bytes([0x03, 0x02, 0x02, 0xA4]), der)   # 키 용도 BIT STRING: 남는 비트 2(엄격한 브라우저 규격)
            self.assertIn(bytes([0x87, 0x04, 192, 168, 0, 10]), der)  # 주소(SAN)에 PC IP
            self.assertEqual(len(tlscert.fingerprint().split(":")), 32)
            self.assertFalse(tlscert.ensure(["192.168.0.10"])[2])     # 있으면 다시 만들지 않음
        finally:
            if old is None:
                os.environ.pop("APPDATA", None)
            else:
                os.environ["APPDATA"] = old

    def test_standards_tax_factor_netdebt(self):
        from analyzer import standards
        self.assertAlmostEqual(standards.statutory_marginal(2025, 5000e8), 0.264)    # 24% × 1.1
        self.assertAlmostEqual(standards.statutory_marginal(2026, 5000e8), 0.275)    # 25% × 1.1 (2026년 1%p 환원)
        self.assertAlmostEqual(standards.statutory_marginal(2025, 100e8), 0.209)     # 19% × 1.1
        self.assertAlmostEqual(standards.statutory_marginal(2020, 1e8), 0.11)        # 10% × 1.1
        t, _ = standards.marginal_tax(2025, 5e8, [500e8, 600e8, -10e8, 400e8])        # 일시적으로 작은 해 → 정상 이익(중앙값 450억) 구간
        self.assertAlmostEqual(t, 0.231)
        self.assertEqual(standards.cons_factor({"ch": {3: -6.0}, "tag": {3: None}}, "op_income")[0], 0.73)
        self.assertEqual(standards.cons_factor({"ch": {3: -4.9}, "tag": {3: None}}, "eps")[0], 0.83)
        self.assertEqual(standards.cons_factor(None, "revenue")[0], 1.0)
        vals = {(2025, "acc_debt"): 100.0, (2025, "acc_cash"): 30.0, (2025, "acc_cash_only"): 30.0, (2025, "acc_lease_face"): 0.0}
        get = lambda y, k, per="FY": vals.get((y, k))
        nd = standards.net_debt(get, 2025, "FY", {"lease": 20.0, "stfin": 5.0})
        self.assertEqual((nd["debt"], nd["cash"], nd["nd"]), (120.0, 35.0, 85.0))   # 리스(주석) 더하고 단기금융(주석) 빼기
        sh = standards.shares(lambda y, k, per="FY": {"shares_common": 1000, "shares_pref": 10, "treasury_common": 50}.get(k), 2025)
        self.assertEqual(sh[0], 960)

    def test_same_dcf_in_valuation_and_value5(self):
        """같은 이름이면 같은 식: 화면 G의 DCF와 화면 O의 ① DCF가 실적 연도에 같은 값"""
        from analyzer import valuation, value5
        pipeline.analyze("253450", 2026, offline=True, conn=self.conn)
        P = config.periods(2026)
        vr = valuation.run(self.conn, "253450", P)["rows"]
        G = {r["year"]: r for r in vr}
        res = value5.compute(value5.inputs(self.conn, "253450", P, vr))["rows"]
        n = 0
        for y, o in res.items():
            g = G.get(y)
            if g and g["kind"] == "실적" and g["values"].get("dcf") is not None:
                self.assertAlmostEqual(g["values"]["dcf"], o["dcf"], places=3, msg=str(y))
                n += 1
        self.assertGreater(n, 3)


def _make_fake077(path):
    from analyzer import pipeline
    conn = db.connect(path)
    code = "T77360"
    db.ensure_company(conn, code, "가상하이메탈")
    db.set_induty(conn, code, "262")
    E = 1e8
    old, new = 21_213_373, 45_402_164
    yrs = {2021: dict(rev=1200, op=150, ni=320, nio=318, eps=1502, eqo=12_274 * old / E, eq=12_274 * old / E, liab=0.20, sh=old),
           2022: dict(rev=1500, op=120, ni=60, nio=58, eps=128, eqo=7_200 * new / E, eq=7_200 * new / E, liab=0.76, sh=new),
           2023: dict(rev=1400, op=40, ni=25, nio=-97, eps=125, eqo=7_150 * new / E, eq=7_150 * new / E, liab=0.80, sh=new),
           2024: dict(rev=1300, op=30, ni=-200, nio=-200, eps=-440, eqo=6_897 * new / E, eq=6_897 * new / E, liab=0.95, sh=new),
           2025: dict(rev=1100, op=37, ni=-1157, nio=None, eps=-2548, eqo=4_544 * new / E, eq=4_544 * new / E, liab=0.95, sh=new)}
    for y, d in yrs.items():
        put = lambda k, v: v is not None and db.put_fact(conn, code, y, k, v, unit="원", basis="CFS", source="DART", source_ref=f"R{y}")
        put("acc_revenue", d["rev"] * E); put("acc_op", d["op"] * E); put("acc_ni", d["ni"] * E)
        put("acc_ni_owner", None if d["nio"] is None else d["nio"] * E); put("acc_eps_basic", d["eps"])
        put("acc_eq_owner", d["eqo"] * E); put("acc_eq", d["eq"] * E); put("acc_liab", d["liab"] * d["eq"] * E)
        put("acc_assets", (1 + d["liab"]) * d["eq"] * E)
        put("acc_debt", 0.6 * d["liab"] * d["eq"] * E); put("acc_cash", 50 * E)
        put("acc_ocf", 60 * E); put("acc_capex_ppe", 155.6 * E); put("acc_dep", 80 * E)
        put("acc_int_paid_fin", 100 * E if y == 2025 else 20 * E)
        db.put_fact(conn, code, y, "shares_common", d["sh"], unit="주", basis="-", source="DART", source_ref=f"S{y}")
        db.put_fact(conn, code, y, "price_close", 10000 if y < 2022 else 9000, unit="원", basis="-", source="Kiwoom", source_ref="adj")   # 수정주가
        db.put_fact(conn, code, y, "price_close_raw", 20000 if y < 2022 else 9000, unit="원", basis="-", source="Kiwoom", source_ref="raw")  # 당시 실제 종가
    pipeline.ensure_capital(conn)
    # 2022-03 무상증자 100%(21,213,373주) + 2022-08 유상증자(보정 안 함)
    conn.execute("INSERT INTO capital_events VALUES (?,?,?,?,?,?,?)", (code, "2022-03-15", "무상증자", "보통주", 21_213_373, "X1", db.now()))
    conn.execute("INSERT INTO capital_events VALUES (?,?,?,?,?,?,?)", (code, "2022-08-10", "유상증자(제3자배정)", "보통주", 2_975_418, "X2", db.now()))
    for ty, m, v, n in [(2026, "op_income", 339, 2), (2026, "net_income", 413, 2), (2026, "revenue", 1400, 2), (2026, "eps", 910, 2),
                        (2027, "op_income", 380, None), (2027, "net_income", 300, None), (2027, "eps", 660, None), (2027, "revenue", 1500, None),
                        (2028, "op_income", 420, None), (2028, "eps", 720, None), (2028, "revenue", 1600, None)]:
        db.add_consensus(conn, code, ty, m, v, "WiseReport", "2026-11-20", unit="억원" if m != "eps" else "원", n_estimates=n)
    db.add_consensus_history(conn, code, [(2026, "eps", "2026-08-28", 484, "원"), (2026, "eps", "2026-11-20", 910, "원"),
                                          (2026, "op_income", "2026-08-28", 329, "억원"), (2026, "op_income", "2026-11-20", 339, "억원")])
    db.put_fact(conn, code, 2026, "acc_revenue", 993 * E, period="Q3", unit="원", basis="CFS", source="DART", source_ref="Q3")
    db.put_fact(conn, code, 2026, "acc_op", 196 * E, period="Q3", unit="원", basis="CFS", source="DART", source_ref="Q3")
    conn.commit()
    return conn, code


def _hy_doc(rnd, face, coupon, maturity, stepup, pay, purpose, correction=False):
    """DART 신종자본증권 발행 공시 본문 XML 흉내(대문자 TABLE·TR·TD·TE — 실제 원문 구조, 2026-09-17 코오롱인더 공시 표에서 줄만 옮김)"""
    def tr(*cells):
        return "<TR>" + "".join(f"<TD>{c}</TD>" if i == 0 else f"<TE>{c}</TE>" for i, c in enumerate(cells)) + "</TR>"
    head = ""
    if correction:
        head = "<TABLE>" + tr("정정사항", "정정전", "정정후") + tr("4. 사채의 이율 - 표면이자율 (%)", "9.999", coupon) + \
               tr("1. 사채의 종류", "회차", "99") + "</TABLE>"
    body = "<TABLE>" + tr("1. 사채의 종류", "회차", rnd, "종류", "무기명식 이권부 무보증 후순위사채 (채권형 신종자본증권)") + \
        tr("2. 사채의 권면(전자등록)총액 (원)", f"{int(face):,}") + tr("4. 사채의 이율", "표면이자율 (%)", coupon) + tr("만기이자율 (%)", "-") + \
        tr("5. 사채만기일(기간)", maturity, "30년") + \
        tr("금리상향조정(Step up)조건 등<BR/>이자율 조정 조건", f"(가) 최초이자율 연 {coupon}%. (나) 본 사채의 이자율은 (i) 본 사채의 발행일로부터 "
           f"3년째 되는 날인 {stepup}(이하 \"이자율조정일1\"이라 한다), (ii) ...") + \
        tr("7. 원금상환방법", "조기상환 가능시점ㆍ조건<BR/>및 방법", "(가) 사채권자는 중도상환을 요구할 수 없다. (나) 발행회사는 (i) 본 사채의 발행일로부터 "
           "3년이 경과한 날 및 그 이후 도래하는 각 이자지급일 ...") + \
        tr("10. 청약일", pay) + tr("11. 납입일", pay) + tr("19. 기타 투자판단에 참고할 사항") + "</TABLE>" + \
        f"<P>【조달자금의 구체적 사용 목적】</P><P>본 사채는 재무건전성 개선(자본 확충)을 목적으로 발행하며, {purpose}</P>"
    return f'<?xml version="1.0" encoding="utf-8"?><DOCUMENT>{head}{body}</DOCUMENT>'


def _make_fakekolon(path, hybrid=True):
    """v4.2(2026-12-07) 시험용 가상 회사 — 코오롱인더 명세의 기대값을 그대로 넣음(억원)"""
    from analyzer import pipeline
    conn = db.connect(path)
    code = "T20110"
    db.ensure_company(conn, code, "가상인더")
    db.set_induty(conn, code, "201")
    E = 1e8
    put = lambda y, k, v, per="FY", ref=None: db.put_fact(conn, code, y, k, v, period=per, unit="원", basis="CFS", source="DART",
                                                          source_ref=ref or f"R{y}{per}")
    for y, d in {2024: dict(rev=52000, op=1500, nio=986.1, hy=192.4, debt=24674, cur=15728, cash=2524, st=686, ip=900),
                 2025: dict(rev=50000, op=1089, nio=382.9, hy=313.5, debt=25629, cur=15027, cash=2638, st=1096, ip=1050)}.items():
        put(y, "acc_revenue", d["rev"] * E); put(y, "acc_op", d["op"] * E); put(y, "acc_ni", d["nio"] * E); put(y, "acc_ni_owner", d["nio"] * E)
        sh = 27_515_906 + 2_767_860 - 3_775
        put(y, "acc_eps_basic", round((d["nio"] - d["hy"]) * E / sh))
        put(y, "acc_eq_owner", 30000 * E); put(y, "acc_eq", 31000 * E); put(y, "acc_liab", 40000 * E); put(y, "acc_assets", 71000 * E)
        put(y, "acc_debt", d["debt"] * E); put(y, "acc_debt_cur", d["cur"] * E); put(y, "acc_cash_only", d["cash"] * E); put(y, "acc_cash", d["cash"] * E)
        put(y, "acc_stfin", d["st"] * E); put(y, "acc_lease_face", 0); put(y, "acc_hybrid", 4471.6 * E)
        if hybrid:
            put(y, "acc_hybrid_dist", d["hy"] * E)
        put(y, "acc_ocf", 3000 * E); put(y, "acc_capex_ppe", 2000 * E); put(y, "acc_int_paid", d["ip"] * E); put(y, "acc_dep", 2500 * E)
        for k, v in (("shares_common", 27_515_906), ("shares_pref", 2_767_860), ("treasury_common", 3_775), ("treasury_pref", 0)):
            db.put_fact(conn, code, y, k, v, unit="주", basis="-", source="DART", source_ref=f"S{y}")
        db.put_fact(conn, code, y, "price_close", 40000, unit="원", basis="-", source="Kiwoom", source_ref="adj")
        db.put_fact(conn, code, y, "price_close_raw", 40000, unit="원", basis="-", source="Kiwoom", source_ref="raw")
    # 2025 3분기 누적(전년 같은 기간) · 2026 3분기 누적·3분기말
    for k, v in (("acc_op", 938), ("acc_int_paid", 780), ("acc_ocf", 2000), ("acc_capex_ppe", 1500), ("acc_revenue", 37000), ("acc_dep", 1800)):
        put(2025, k, v * E, "Q3", "Q3-2026")
    for k, v in (("acc_op", 1969), ("acc_int_paid", 799), ("acc_ocf", 2500), ("acc_capex_ppe", 1400), ("acc_revenue", 38000), ("acc_dep", 1900),
                 ("acc_debt", 25364), ("acc_debt_cur", 19411), ("acc_cash_only", 2216), ("acc_cash", 2216), ("acc_stfin", 671), ("acc_lease_face", 0),
                 ("acc_hybrid", 4471.6), ("acc_eq_owner", 30500), ("acc_eq", 31500), ("acc_liab", 41000)):
        put(2026, k, v * E, "Q3", "Q3-2026")
    for k, v in (("shares_common", 29_946_032), ("shares_pref", 2_767_860), ("treasury_common", 3_775), ("treasury_pref", 0)):
        db.put_fact(conn, code, 2026, k, v, period="Q3", unit="주", basis="-", source="DART", source_ref="SQ3", as_of="2026-09-30")
    db.put_fact(conn, code, 2026, "price_close", 35200, period="ASOF", unit="원", basis="-", source="Kiwoom", source_ref="now", as_of="2026-12-07")
    pipeline.ensure_capital(conn)
    conn.execute("INSERT INTO capital_events VALUES (?,?,?,?,?,?,?)", (code, "2026-04-01", "합병", "보통주", 2_430_126, "M1", db.now()))
    for ty, m, v in [(2026, "op_income", 2600), (2026, "net_income", 900), (2026, "eps", 1950), (2026, "roe", 3.0), (2026, "bps", 99000),
                     (2027, "op_income", 3200), (2027, "net_income", 1400), (2027, "eps", 3600), (2027, "roe", 4.5), (2027, "bps", 101000)]:
        db.add_consensus(conn, code, ty, m, v, "WiseReport", "2026-11-20", unit="억원" if m in ("op_income", "net_income") else "원", n_estimates=8)
    db.add_segments(conn, code, "2026-03", [("필름/전자재료", 12.0, None, "%", None), ("화학", 30.0, None, "%", None), ("산업자재", 58.0, None, "%", None)],
                    kind="mix", source="WiseReport")
    db.add_segments(conn, code, "2026-09", [("필름/전자재료", 0.0, None, "%", None), ("화학", 42.0, None, "%", None), ("산업자재", 58.0, None, "%", None)],
                    kind="mix", source="WiseReport")
    conn.commit()
    return conn, code


if __name__ == "__main__":
    unittest.main()
