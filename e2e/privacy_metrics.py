"""Compare positive one-person metrics at a fixed production-format publication watermark."""
import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import subprocess
import sys

WATERMARK = datetime(2026, 11, 28, 12, tzinfo=timezone.utc)
RID = "roster_" + "1" * 20


def observation(tree):
    paths = ("app/services/analytics_service.py", "app/services/news_usage_service.py", "app/domain/user_identity.py")
    def source_hashes():
        return {name: hashlib.sha256((tree / name).read_bytes()).hexdigest() for name in paths}
    hashes = source_hashes()
    sys.path[:0] = [str(tree), str(tree / "tests")]
    from test_analytics_service import AnalyticsService, _Analytics, _Directory
    from test_news_usage_dashboard import news_event, repository
    from test_news_usage_service import _roster
    from app.repositories.news_usage_repository import NewsUsageConfiguration
    from app.services.news_usage_service import NewsUsageService
    from app.settings import Settings
    from app.time_window import MetricsTimeWindow

    window = MetricsTimeWindow(start_utc=WATERMARK.replace(hour=0) - timedelta(hours=9), end_utc=WATERMARK,
        timezone="Asia/Tokyo", source="custom", preset="", requested_days=1, bucket_minutes=1440)
    class Publication:
        def publication_snapshot(self):
            return {"published_run_id": "metric-parity", "data_through": WATERMARK, "updated_at": WATERMARK,
                    "latest_run_status": "succeeded"}

    settings = Settings(_env_file=None, monitor_analytics_start_at=window.start_utc.isoformat(),
                        monitor_news_usage_start_at=window.start_utc.isoformat(),
                        monitor_news_usage_source_service="lcs-rag-app")
    directory = _Directory()
    directory.users = [{**directory.users[0], "roster_id": RID, "user_id": "user-stable-1",
                        "name": "試験社員甲", "email": "employee-a@example.invalid"}]
    base = {"roster_id": RID, "user_id": "user-stable-1", "space_id": "lcs", "conversation_id": "chat",
            "valid_question": True, "question_date": "2026-11-28", "area_key": "関西", "mode": "internal",
            "measurement_available": True, "latency_verified": True, "answer_measurement_profile": "runtime_truth_full"}
    rows = []
    for index, (turn, latency, success) in enumerate([("one", 1200, True), ("one", 3200, False), ("two", 1700, True)]):
        rows.append({**base, "request_id": f"attempt-{index}", "turn_id": turn, "total_latency_ms": latency,
                     "question_ts": WATERMARK - timedelta(minutes=10-index), "complete_delivery": success,
                     "answer_measurement_profile": "runtime_truth_full" if success else "terminal_outcome"})
    analytics = AnalyticsService(analytics=_Analytics([*rows, rows[1]]), directory=directory,
                                 pipeline=Publication(), settings=settings)
    overview = analytics.overview(window=window)
    listing = analytics.overview_users(window=window)["users"]
    assert len(listing) == 1
    summary = analytics.user_detail(RID, window=window)
    assert listing[0]["rosterId"] == summary["profile"]["rosterId"] == directory.ensure_analytics_numbers([RID])[RID]

    def qna(row):
        return {"questions": row.get("questions", row.get("userMessageCountInPeriod")),
                "attempts": row["answerAttempts"], "successfulAttemptRate": row["completeDelivery"]["value"],
                "measuredAnswers": row["completeDelivery"]["measuredCount"], "latencyP95Ms": row["p95Latency"]["valueMs"],
                "measuredLatencies": row["p95Latency"]["measuredCount"]}

    employee = {**_roster()[0], **{key:directory.users[0][key] for key in ("roster_id","name","email","user_id")}}
    events = [news_event("detail_view", index, roster_id=RID, source_service="lcs-rag-app",
                         occurred_at=WATERMARK-timedelta(minutes=index), usage_date_jst=WATERMARK.date(),
                         publication_data_through=WATERMARK) for index in (4, 2)]
    source = repository(events, [employee])
    publication = {**source.publications[0], "source_service":"lcs-rag-app", "measurement_start_at":window.start_utc,
                   "data_through":WATERMARK, "updated_at":WATERMARK}
    source.configuration = lambda: NewsUsageConfiguration("enabled","lcs-rag-app",window.start_utc)
    source.publication_snapshot = lambda **kwargs: publication.copy()
    news = NewsUsageService(repository=source, settings=settings, directory=directory)
    reports = [news.dashboard(window=window, roster_id=rid, now=WATERMARK) for rid in ("", RID)]
    for report in [overview["freshness"]["dataThrough"],summary["freshness"]["dataThrough"],
                   *(report["state"]["dataThrough"] for report in reports)]:
        assert datetime.fromisoformat(report.replace("Z","+00:00")) == WATERMARK
    results = {"overview":qna(overview["kpis"]), "overviewPerson":qna(listing[0]), "person":qna(summary["summary"]),
               "newsOverviewClicks":reports[0]["totals"]["contentClicks"],"newsPersonClicks":reports[1]["totals"]["contentClicks"]}
    expected = {"questions":2, "attempts":3, "successfulAttemptRate":2/3, "measuredAnswers":3,
                "latencyP95Ms":3200, "measuredLatencies":3}
    assert all(results[entry] == expected for entry in ("overview","overviewPerson","person")), results
    assert results["newsOverviewClicks"] == results["newsPersonClicks"] == 2, results
    assert hashes == source_hashes(), "source changed during this observation"
    return {"metrics": results, "sourceHashes": hashes}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tree", type=Path, help="Evaluate a single checked-out tree in an isolated interpreter")
    parser.add_argument("--baseline", type=Path)
    parser.add_argument("--candidate", type=Path)
    parser.add_argument("--output", type=Path)
    args=parser.parse_args()
    if args.tree:
        print(json.dumps(observation(args.tree.resolve())))
        return
    if not all((args.baseline,args.candidate,args.output)):
        parser.error("provide --baseline, --candidate and --output")
    def read(tree):
        return json.loads(subprocess.check_output([sys.executable,"-B",__file__,"--tree",str(tree.resolve())]))
    before, after = read(args.baseline),read(args.candidate)
    assert before["metrics"]==after["metrics"]
    base_sha = subprocess.check_output(["git", "rev-parse", "f623e1a^{commit}"], cwd=args.candidate, text=True).strip()
    for name, digest in before["sourceHashes"].items():
        content = subprocess.check_output(["git", "show", f"{base_sha}:{name}"], cwd=args.candidate)
        assert hashlib.sha256(content).hexdigest() == digest, f"incorrect baseline source: {name}"
    evidence = {"baseline":base_sha, "kind":"local services with production-format rows and isolated repository fixtures",
                "watermark":WATERMARK.isoformat(),"employee":RID,"jstDate":"2026-11-28",
                "inputs":{"acceptedTurns":2,"attempts":3,"duplicateAttemptDeliveries":1,"latencyMs":[1200,3200,1700],
                          "successfulOutcomes":[True,False,True],"newsDetailViews":2},
                "before":before,"after":after,"matched":True}
    args.output.write_text(json.dumps(evidence,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")


if __name__=="__main__":
    main()
