# Tests the nightly baseline Lambda with a fake DynamoDB and S3: which vehicles it finds, which trips it uses, what it saves.
from datetime import datetime, timedelta, timezone
import json
from decimal import Decimal
import pytest

from lambdas.baseline import handler as h


class FakeTable:
    """Just enough DynamoDB for handler.py: the two query shapes, paged, and batch_writer."""

    def __init__(self, items, page_size=4):
        self.items = {(i["PK"], i["SK"]): i for i in items}
        self.page_size = page_size

    def query(self, KeyConditionExpression, ExpressionAttributeValues, IndexName=None,
              ExclusiveStartKey=None):
        v = ExpressionAttributeValues
        if IndexName == "GSI1":
            rows = [i for i in self.items.values() if i.get("GSI1PK") == v[":g"]]
        else:
            rows = [i for i in self.items.values()
                    if i["PK"] == v[":pk"] and i["SK"].startswith(v[":p"])]
        rows.sort(key=lambda i: (i["PK"], i["SK"]))
        start = ExclusiveStartKey or 0
        page = rows[start:start + self.page_size]
        out = {"Items": page}
        if start + self.page_size < len(rows):
            out["LastEvaluatedKey"] = start + self.page_size
        return out

    def batch_writer(self, overwrite_by_pkeys=None):
        table = self

        class _BW:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def put_item(self, Item):
                table.items[(Item["PK"], Item["SK"])] = Item
        return _BW()


class FakeS3:
    def __init__(self, vehicles, objects=None):
        self.vehicles, self.objects = vehicles, objects or {}

    def list_objects_v2(self, Bucket, Prefix, Delimiter=None, ContinuationToken=None):
        if Delimiter is None:  # exact-key listing before a GET (tuning settings)
            return {"Contents": [{"Key": k} for k in self.objects if k.startswith(Prefix)]}
        i = int(ContinuationToken or 0)
        out = {"CommonPrefixes": [{"Prefix": f"{Prefix}{self.vehicles[i]}/"}]}
        if i + 1 < len(self.vehicles):
            out["NextContinuationToken"] = str(i + 1)
        return out


    def get_object(self, Bucket, Key):
        import io
        return {"Body": io.BytesIO(json.dumps(self.objects[Key]).encode())}


@pytest.fixture(autouse=True)
def _bucket(monkeypatch):
    monkeypatch.setenv("RAW_BUCKET", "bucket")


class FakeEvents:
    def __init__(self):
        self.entries = []

    def put_events(self, Entries):
        assert len(Entries) <= 10
        self.entries += Entries
        return {"FailedEntryCount": 0, "Entries": []}


def run(table, vehicles=None, s3=None, events=None):
    event = {"vehicle_ids": vehicles} if vehicles else {}
    return h.handler(event, s3=s3 or FakeS3([]), table=table, events=events or FakeEvents())


T0 = datetime(2026, 11, 1, 12, tzinfo=timezone.utc)


def trip_items(vehicle, n, ltft=5.0, version=2, first=0):
    """n committed trips with an ltft_b1_pct warm_cruise summary each."""
    pk, items = f"VEH#{vehicle}", []
    for i in range(first, first + n):
        start = (T0 + timedelta(days=i)).strftime("%Y-%m-%dT%H:%M:%SZ")
        tid = f"{vehicle}{i:04d}"
        items.append({"PK": pk, "SK": f"TRIP#{start}#{tid}", "trip_id": tid, "start": start,
                      "summary_version": Decimal(version)})
        items.append({"PK": pk, "SK": f"SUM#{tid}#ltft_b1_pct", "trip_id": tid,
                      "parameter": "ltft_b1_pct", "summary_version": Decimal(version),
                      "windows": {"warm_cruise": {"count": Decimal(200), "median": Decimal(str(ltft))}},
                      "GSI1PK": f"{pk}#PARAM#ltft_b1_pct", "GSI1SK": start})
    return items


def base(table, vehicle, metric="ltft_b1_pct#warm_cruise"):
    return table.items[(f"VEH#{vehicle}", f"BASE#{metric}")]


def test_writes_one_base_item_per_monitored_metric():
    t = FakeTable(trip_items("car", 10))
    out = run(t, ["car"])
    bases = [k for k in t.items if k[1].startswith("BASE#")]
    assert len(bases) == len(h.bl.MONITORED) + 1  # + the misfire rule
    assert ("VEH#car", "BASE#misfires#trip") in t.items
    item = base(t, "car")
    assert item["status"] == "ok" and item["n_trips"] == 10
    assert item["summary_version"] == 2 and item["rules_version"] == h.bl.RULES_VERSION
    assert isinstance(item["baseline"]["median"], Decimal)  # DynamoDB needs Decimal, not float
    assert out["vehicles"][0]["status"]["ok"] == 1


def test_pages_through_query_results():
    t = FakeTable(trip_items("car", 30), page_size=7)
    run(t, ["car"])
    assert base(t, "car")["n_trips"] == 30


def test_shift_is_reported_and_saved():
    t = FakeTable(trip_items("car", 10) + trip_items("car", 3, ltft=10.0, first=10))
    out = run(t, ["car"])
    assert out["vehicles"][0]["flagged"] == [
        {"metric": "ltft_b1_pct@warm_cruise", "flags": ["unusual_trip", "shift"]}]
    assert base(t, "car")["status"] == "flagged"


def test_uses_newest_summary_version_only():
    # 8 trips still on v1 (mid-reprocess), 6 already on v2
    t = FakeTable(trip_items("car", 8, version=1) + trip_items("car", 6, version=2, first=8))
    out = run(t, ["car"])
    v = out["vehicles"][0]
    assert v["summary_version"] == 2 and v["trips_skipped_old_version"] == 8
    assert base(t, "car")["n_trips"] == 6


def test_vehicle_without_trips():
    out = run(FakeTable([]), ["ghost"])
    assert out["vehicles"] == [{"vehicle": "ghost", "trips": 0, "status": "no_trips"}]


def test_vehicles_come_from_s3_folders(monkeypatch):
    monkeypatch.setenv("RAW_BUCKET", "bucket")
    t = FakeTable(trip_items("a", 2) + trip_items("b", 2))
    out = run(t, s3=FakeS3(["a", "b"]))
    assert [v["vehicle"] for v in out["vehicles"]] == ["a", "b"]
    assert ("VEH#a", "BASE#ltft_b1_pct#warm_cruise") in t.items
    assert ("VEH#b", "BASE#ltft_b1_pct#warm_cruise") in t.items


def test_rerun_overwrites_instead_of_adding():
    t = FakeTable(trip_items("car", 10))
    run(t, ["car"])
    n = len(t.items)
    run(t, ["car"])
    assert len(t.items) == n


def test_saves_metric_description_for_the_report():
    t = FakeTable(trip_items("car", 10))
    run(t, ["car"])
    assert "fuel trim" in base(t, "car")["why"].lower()


def test_announces_one_event_per_vehicle_with_trips():
    ev = FakeEvents()
    t = FakeTable(trip_items("car", 10))
    run(t, ["car", "ghost"], events=ev)
    assert len(ev.entries) == 1
    e = ev.entries[0]
    assert e["Source"] == "drivewise.baseline" and e["DetailType"] == "BaselineCompleted"
    assert json.loads(e["Detail"])["vehicle"] == "car"


def test_flagged_metric_opens_an_issue_and_it_persists():
    table = FakeTable(trip_items("car", 8, ltft=2.0) + trip_items("car", 3, ltft=12.0, first=8))
    out = run(table, ["car"])["vehicles"][0]
    assert "ltft_b1_pct@warm_cruise" in out["issues_open"]
    issues = [i for (_, sk), i in table.items.items() if sk.startswith("ISSUE#")]
    assert {i["metric"] for i in issues} >= {"ltft_b1_pct@warm_cruise"}
    first = next(i for i in issues if i["metric"] == "ltft_b1_pct@warm_cruise")
    assert first["status"] == "open" and first["since"] <= first["opened"]
    run(table, ["car"])  # second run updates the same issue, no duplicate
    again = [i for (_, sk), i in table.items.items() if sk.startswith("ISSUE#ltft_b1_pct@warm_cruise")]
    assert len(again) == 1
